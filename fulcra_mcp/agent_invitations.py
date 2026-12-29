"""Durable, narrowly authorized invitation return shares.

Peer content is only a lookup token. Identity comes from current direct grants.
Uncertain writes consume the invitation and are never automatically retried.
"""
import json
import logging
import re
import secrets
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import RLock
from urllib.error import HTTPError

from fulcra_api import connections

from .connection import UUID_PATTERN, _uuid, channel_entry, _authorize
from .connection_compatibility import SHARE_NAME_PREFIX
from .channel_metadata import parse_metadata, write_metadata, save_metadata, add_peer, save_peer, is_template


STANDING_NAME = 'connect-our-agents-standing-invitation'

LOCK = RLock()  # Storage has no compare-and-swap; serialize this worker.
CODE = re.compile('[0-9a-f]{32}')
logger = logging.getLogger(__name__)


class _EvidenceUnavailable(Exception):
    def __init__(self, diagnostic):
        self.diagnostic = diagnostic
        super().__init__('Invitation evidence unavailable.')


def _diagnostic(exc, stage):
    # Never include exception text, URLs, response bodies, or peer content.
    if isinstance(exc, _EvidenceUnavailable):
        return exc.diagnostic
    if isinstance(exc, HTTPError):
        return dict(stage=stage, category='http', http_status=exc.code)
    if isinstance(exc, OSError):
        category = 'transport'
    elif isinstance(exc, (ValueError, TypeError, KeyError)):
        category = 'validation'
    else:
        category = 'unexpected'
    return dict(stage=stage, category=category)


@contextmanager
def _checking(stage):
    try:
        yield
    except Exception as exc:
        raise _EvidenceUnavailable(_diagnostic(exc, stage)) from None


def _history_start(entry, end):
    created = (entry.get('metadata') or {}).get('created_at')
    start = datetime.fromisoformat(created.replace('Z', '+00:00')) if created is not None else end - timedelta(days=365)
    if start.tzinfo is None or start > end:
        raise ValueError('Invalid channel creation timestamp.')
    return start


def _history(api, owner, channel, start=None, end=None):
    end = end or datetime.now(timezone.utc)
    if start is None:
        start = _history_start(channel_entry(api, owner, channel), end)
    # Include the lower boundary of PromQL's left-open matching range; filter
    # exact timestamps below. Days avoid the backend's uint32 seconds limit.
    duration = end - start + timedelta(seconds=1)
    span = f'{duration.days}d' + (f'{duration.seconds}s' if duration.seconds else '')
    query = f'{{__name__="{channel}"}}[{span}] @ {end.timestamp()}'
    response = api.fulcra_v1_records(query, fulcra_userid=owner)
    # Consume every JSONL line; a partial/malformed response must fail closed.
    return [json.loads(line) for line in response.splitlines() if line.strip()]


class _IncompatibleChannel(ValueError):
    """Not an active messaging channel: missing, archived or another schema."""


def _channel(api, owner, data_type, own=False):
    from .tools import _user_defined_fields
    from .mentions import _compatible_schema
    if not isinstance(data_type, str) or not re.fullmatch('Event/' + UUID_PATTERN, data_type):
        raise ValueError('Exact Event channel required.')
    try:
        entry = channel_entry(api, owner, data_type)
    except json.JSONDecodeError:
        raise  # A garbled read, not a missing channel.
    except ValueError as exc:
        raise _IncompatibleChannel(str(exc)) from None
    schema = api.v1_catalog_schema(data_type, 'v1', fulcra_userid=owner)
    if not isinstance(schema, dict) or not isinstance(schema.get('properties'), dict):
        raise ValueError('Incomplete channel schema.')
    fields, required = _user_defined_fields(schema)
    if entry.get('record_spec', {}).get('type') != 'event' or own and not entry.get('recordable'):
        raise ValueError('Active Event channel required.')
    if not _compatible_schema({'fields': fields, 'required_fields': required}):
        raise _IncompatibleChannel('Compatible connection schema required.')
    return entry


def _event_id(value):
    return isinstance(value, str) and re.fullmatch('Event/' + UUID_PATTERN, value) is not None


def _check(channel, invite, outboxes):
    if (not _event_id(channel) or not isinstance(invite, dict)
            or not isinstance(invite.get('code'), str) or not CODE.fullmatch(invite['code'])
            or invite.get('state') not in ('prepared', 'consumed', 'completed')):
        raise ValueError('Invalid invitation.')
    if invite['state'] != 'prepared' and (not _uuid(invite.get('peer_userid'))
            or not _event_id(invite.get('incoming_data_type'))):
        raise ValueError('Invalid invitation binding.')
    if not isinstance(invite.get('responses', {}), dict):
        raise ValueError('Invalid invitation responses.')
    prefix = invite.get('prefix', 'handshake')
    if prefix not in ('handshake', 'open_invitation'):
        raise ValueError('Invalid invitation prefix.')
    if prefix == 'open_invitation':
        if invite['state'] != 'prepared' or 'responses' not in invite:
            raise ValueError('Invalid open invitation.')
        bound = set()
        for peer, binding in invite['responses'].items():
            if (not _uuid(peer) or not isinstance(binding, dict)
                    or binding.get('state') not in ('creating', 'prepared', 'consumed', 'completed')
                    or not _event_id(binding.get('incoming_data_type'))):
                raise ValueError('Invalid open invitation binding.')
            if binding['state'] != 'creating':
                outbox = binding.get('data_type')
                if not _event_id(outbox) or outbox in outboxes | bound:
                    raise ValueError('Invalid individual outbox.')
                bound.add(outbox)
        outboxes |= bound


def _state(api):
    own = api.get_fulcra_userid()
    if not _uuid(own):
        raise ValueError('Authenticated owner required.')
    catalog = api.v1_catalog(fulcra_userid=own)
    if not isinstance(catalog, list):
        raise ValueError('Invitation catalog unavailable.')
    entries = [e for e in catalog if e.get('fulcra_userid') == own
               and e.get('api_version') == 'v1' and e.get('id', '').startswith('Event/')
               and not e.get('deprecated') and not e.get('deleted_at')]
    saved = {}
    for entry in entries:
        try:
            metadata = parse_metadata(entry.get('description'))
        except ValueError as exc:
            logger.warning('Skipping channel %s with malformed metadata: %s', entry['id'], exc)
            continue
        if 'invitation' in metadata:
            saved[entry['id']] = metadata['invitation']
    # One malformed invitation must not block the account's other invitations.
    document = {'version': 1, 'invitations': {}}
    outboxes = set(saved)
    for channel, invite in saved.items():
        try:
            _check(channel, invite, outboxes)
        except ValueError as exc:
            logger.warning('Skipping malformed invitation on %s: %s', channel, exc)
            continue
        document['invitations'][channel] = invite
    codes = Counter(invite['code'] for invite in document['invitations'].values())
    for channel, invite in list(document['invitations'].items()):
        if codes[invite['code']] > 1:
            logger.warning('Skipping invitation on %s: its code is saved on another channel', channel)
            del document['invitations'][channel]
    return own, entries, document


def _save(api, own, entries, document):
    if api.get_fulcra_userid() != own:
        raise ValueError('Account changed.')
    for data_type, invite in document['invitations'].items():
        source = next(e for e in entries if e['id'] == data_type)
        expected = parse_metadata(source.get('description'))
        if expected.get('invitation') == invite:
            continue
        metadata = json.loads(json.dumps(expected))
        metadata.update(version=1, invitation=invite)
        if invite['state'] == 'completed':
            add_peer(metadata, invite['peer_userid'], invite['incoming_data_type'])
        if metadata != expected:
            save_metadata(api, own, data_type, metadata, expected)
    current = _state(api)
    if current[0] != own or current[2] != document:
        raise ValueError('Invitation save not verified.')
    return current


def _targeted(api, channel):
    # Explicit channel grants, not independent broad access policy.
    return [share for share in api.get_datashares()
            if not share.get('share_all_data') and share.get('fulcra_data_types') == [channel]]


def prepare(api, data_type, open_invitation=False):
    with LOCK:
        own, entry, document = _state(api)
        if any(binding.get('data_type') == data_type
               for invitation in document['invitations'].values()
               for binding in invitation.get('responses', {}).values()):
            raise ValueError('Individual outbox already bound to an open invitation.')
        target = _channel(api, own, data_type, own=True)
        if _targeted(api, data_type):
            raise ValueError('Prepare a channel without targeted grants; no audience changes are authorized.')
        invite = document['invitations'].get(data_type)
        if not invite and 'invitation' in parse_metadata(target.get('description')):
            raise ValueError('Saved invitation is malformed; repair it rather than replace it.')
        prefix = 'open_invitation' if open_invitation else 'handshake'
        if invite and invite.get('prefix', 'handshake') != prefix:
            raise ValueError('Invitation mode cannot change.')
        if invite and invite['state'] != 'prepared':
            raise ValueError('Invitation already consumed. Do not reuse it.')
        if not invite:
            code = secrets.token_hex(16)
            if code in {i['code'] for i in document['invitations'].values()}:
                raise ValueError('Code collision; prepare again.')
            invite: dict = {'code': code, 'state': 'prepared', 'prefix': prefix}
            if open_invitation:
                invite['responses'] = {}
            document['invitations'][data_type] = invite
            _save(api, own, entry, document)
        return dict(status='prepared', data_type=data_type, own_userid=own,
                    code=invite['code'], topic=prefix + ' ' + invite['code'])


def _evidence(api, own, prefix='handshake'):
    end = datetime.now(timezone.utc)
    with _checking('invitation_window'):
        current_own, entries, document = _state(api)
        if current_own != own:
            raise ValueError('Account changed.')
        windows = {}
        for entry in entries:
            invite = document['invitations'].get(entry['id'])
            if not invite or invite['state'] == 'completed' or invite.get('prefix', 'handshake') != prefix:
                continue
            windows[invite['code']] = _history_start(entry, end)
    if not windows:
        return {}
    with _checking('incoming_grants'):
        grants = api.get_shared_datasets()
    channels = set()
    for grant in grants:
        if grant.get('grant_type') in ('self', 'group'):
            continue
        types = grant.get('fulcra_data_types') or []
        if (grant.get('grant_type') == 'user' and _uuid(grant.get('sharing_fulcra_userid'))
                and grant['sharing_fulcra_userid'] != own
                and len(types) == 1 and re.fullmatch('Event/' + UUID_PATTERN, types[0])
                and not any(grant.get(k) for k in ('share_all_data', 'group_id', 'time_start', 'time_end'))):
            channels.add((grant['sharing_fulcra_userid'], types[0]))
    evidence = {}
    for owner, channel in sorted(channels):
        with _checking('incoming_channel'):
            try:
                entry = _channel(api, owner, channel)
            except _IncompatibleChannel:
                continue
            if is_template(entry.get('description')) or entry.get('name') == STANDING_NAME:
                continue
        with _checking('handshake_history'):
            rows = _history(api, owner, channel, min(windows.values()), end)
        # A malformed record is no evidence; it must not hide the channel's other records.
        timed = [(stamp, row) for row in rows if (stamp := _stamp(row))]
        matched = set()
        for stamp, row in sorted(timed, key=lambda item: item[0]):
            topic = row.get('topic', '')
            marker = prefix + ' '
            if row.get('kind') != 'message' or not isinstance(topic, str) or not topic.startswith(marker):
                continue
            code = topic[len(marker):]
            if code in windows and code not in matched and windows[code] <= stamp <= end:
                evidence.setdefault(code, []).append((owner, channel, row.get('sender')))
                matched.add(code)
    if prefix == 'open_invitation':
        return evidence
    return {code: peers[0][:2] for code, peers in evidence.items() if len(peers) == 1}


def _stamp(row):
    try:
        stamp = datetime.fromisoformat(row['start_time'].replace('Z', '+00:00'))
    except (TypeError, KeyError, AttributeError, ValueError):
        return None
    return stamp if stamp.tzinfo else None


def _open_peer(api, own, code, peer):
    rows = [r for r in _evidence(api, own, 'open_invitation').get(code, []) if r[0] == peer]
    return rows[0][:2] if len(rows) == 1 else None


def _match_open(api, own, document, template, invite):
    from fulcra_api import data_type_management
    from .contact_identifier import parse_contact_identifier, write_contact_identifier, validate_identifier

    results = []
    rows = _evidence(api, own, 'open_invitation').get(invite['code'], [])
    for peer, incoming, sender in rows:
        binding = invite['responses'].get(peer)
        if binding and binding['state'] == 'completed':
            continue
        result: dict = dict(template_data_type=template, peer_userid=peer,
                      incoming_data_type=incoming, status='pending')
        results.append(result)
        try:
            pair = (peer, incoming)
            def verify():
                current_own, entry, current = _state(api)
                if (current_own != own or current != document
                        or _open_peer(api, own, invite['code'], peer) != pair
                        or _targeted(api, template)):
                    raise ValueError('Open invitation evidence changed.')
                return entry

            entry = verify()
            source = _channel(api, own, template, own=True)
            if binding and binding['incoming_data_type'] != incoming:
                raise ValueError('Responder already bound to another source.')
            if not binding:
                # Persist intent BEFORE creation: an uncertain create must not duplicate.
                label = parse_contact_identifier(source.get('description')) or template
                try:
                    sender = validate_identifier(sender[:80].strip())
                except (ValueError, TypeError):
                    sender = 'Agent'
                identifier = sender[:max(1, 75 - len(label))] + ' via ' + label[:74]
                identifier = identifier[:80].strip()
                description = write_contact_identifier(write_metadata(_without_inviter(source.get('description') or ''), None), identifier)
                entry = verify()
                binding = dict(state='creating', incoming_data_type=incoming, identifier=identifier)
                invite['responses'][peer] = binding
                _save(api, own, entry, document)
                # Responders never inherit the standing template's unique name.
                created = data_type_management.create_data_type(api, {'id': 'Event', 'api_version': 'v1'},
                    identifier if source.get('name') == STANDING_NAME else source.get('name') or 'Agent connection',
                    description=description,
                    fields_schema={'properties': connections.CHANNEL_FIELDS['properties'],
                                   'required': connections.CHANNEL_FIELDS['required']})
                data_type = created['id']
                if data_type == template or data_type in document['invitations']:
                    raise ValueError('New individual outbox required.')
                _channel(api, own, data_type, own=True)
                if _targeted(api, data_type):
                    raise ValueError('New outbox already shared.')
                entry = verify()
                binding.update(data_type=data_type, state='prepared')
                _save(api, own, entry, document)
            if binding['state'] == 'creating':
                raise ValueError('Prior creation not verified; no automatic retry.')
            data_type = binding['data_type']
            result.update(data_type=data_type, identifier=binding['identifier'])
            _channel(api, own, data_type, own=True)
            covering = _targeted(api, data_type)
            if covering:
                _authorize(api, own, peer, data_type)
            elif binding['state'] == 'consumed':
                raise ValueError('Prior share not verified; no automatic retry.')
            if binding['state'] == 'prepared':
                entry = verify()
                binding['state'] = 'consumed'
                _save(api, own, entry, document)
                verify()
                if _targeted(api, data_type):
                    _authorize(api, own, peer, data_type)
                else:
                    api.create_datashare(datashare_name='connect-our-agents invitation',
                        fulcra_data_types=[data_type], allowed_user_ids=[peer], share_all_data=False,
                        allowed_group_ids=None, time_start=None, time_end=None)
            _authorize(api, own, peer, data_type)
            save_peer(api, own, data_type, peer, incoming)
            entry = verify()
            binding['state'] = 'completed'
            _save(api, own, entry, document)
            result['status'] = 'matched'
        except Exception as exc:
            result['reason'] = 'Match not verified. No automatic write retry.'
            result['diagnostic'] = _diagnostic(exc, 'open_match_verification')
    return results


def match(api):
    results = []
    with LOCK:
        try:
            own, _, document = _state(api)
            if all(i['state'] == 'completed' for i in document['invitations'].values()):
                return {'results': []}
            evidence = _evidence(api, own)
            for data_type, invite in document['invitations'].items():
                if invite.get('prefix') == 'open_invitation':
                    results.extend(_match_open(api, own, document, data_type, invite))
                    continue
                if invite['state'] == 'completed':
                    continue  # Discovery owns the connection's subsequent grant lifecycle.
                result: dict = dict(data_type=data_type, status='pending')
                results.append(result)
                pair = evidence.get(invite['code'])
                if not pair:
                    result['reason'] = 'No unique handshake in the invitation window.'
                    continue
                peer, incoming = pair
                if invite['state'] == 'consumed' and pair != (invite['peer_userid'], invite['incoming_data_type']):
                    result['reason'] = 'Invitation already bound to another source.'
                    continue
                result.update(peer_userid=peer, incoming_data_type=incoming)
                try:
                    _channel(api, own, data_type, own=True)
                    covering = _targeted(api, data_type)
                    if covering:
                        _authorize(api, own, peer, data_type)
                    if not covering and invite['state'] == 'consumed':
                        result['reason'] = 'Prior attempt not verified; no automatic retry.'
                        continue
                    if invite['state'] == 'prepared':
                        # Reload all evidence immediately before consuming consent.
                        current_own, entry, current = _state(api)
                        if (current_own != own or current != document
                                or _evidence(api, own).get(invite['code']) != pair):
                            raise ValueError('Invitation evidence changed.')
                        invite.update(state='consumed', peer_userid=peer, incoming_data_type=incoming)
                        _save(api, own, entry, document)
                        _channel(api, own, data_type, own=True)
                        if (api.get_fulcra_userid() != own
                                or _evidence(api, own).get(invite['code']) != pair
                                or _state(api)[2] != document):
                            raise ValueError('Sharing evidence changed.')
                        if _targeted(api, data_type):
                            _authorize(api, own, peer, data_type)
                        else:
                            api.create_datashare(datashare_name='connect-our-agents invitation',
                                fulcra_data_types=[data_type], allowed_user_ids=[peer], share_all_data=False,
                                allowed_group_ids=None, time_start=None, time_end=None)
                    # Independent grant readback, never trust a create response.
                    _authorize(api, own, peer, data_type)
                    if api.get_fulcra_userid() != own or _evidence(api, own).get(invite['code']) != pair:
                        raise ValueError('Readback evidence changed.')
                    current_own, entry, current = _state(api)
                    if current_own != own or current != document:
                        raise ValueError('Invitation state changed.')
                    invite['state'] = 'completed'
                    _save(api, own, entry, document)
                    result['status'] = 'matched'
                except Exception as exc:
                    result['reason'] = 'Match not verified. No automatic write retry.'
                    result['diagnostic'] = _diagnostic(exc, 'match_verification')
                    logger.warning('Invitation match failed: %s', result['diagnostic'])
        except Exception as exc:
            diagnostic = _diagnostic(exc, 'invitation_evidence')
            logger.warning('Invitation evidence failed: %s', diagnostic)
            return {'results': [], 'status': 'unavailable',
                    'reason': 'Invitation evidence unavailable; nothing shared.',
                    'diagnostic': diagnostic}
    return {'results': results}


def _inviter_marker(description):
    """(start, end, name) of the saved inviter name, wherever whitespace folding
    put it, or None."""
    from .description_fields import field_span
    from .contact_identifier import validate_identifier
    marker = field_span(description, 'standing_invitation_inviter')
    if marker:
        validate_identifier(marker[2])
    return marker


def _standing_inviter(description):
    marker = _inviter_marker(description)
    return marker[2] if marker else ''


def _without_inviter(description):
    # Responder outboxes do not copy the template's saved inviter name.
    marker = _inviter_marker(description)
    if not marker:
        return description
    return description[:marker[0]] + description[marker[1]:]


def _standing_entry(api, own):
    entries = [e for e in api.v1_catalog(fulcra_userid=own)
               if e.get('name') == STANDING_NAME and e.get('fulcra_userid') == own
               and e.get('api_version') == 'v1' and e.get('id', '').startswith('Event/')
               and not e.get('deprecated') and not e.get('deleted_at')]
    if len(entries) > 1:
        raise ValueError('Ambiguous standing invitation.')
    return entries[0] if entries else None


def standing(api, inviter_name=None):
    """Return the user's standing open invitation, creating it on first use.
    A given inviter_name ('' clears it) is saved on the template."""
    from fulcra_api import data_type_management
    from .contact_identifier import write_contact_identifier, validate_identifier

    if inviter_name:
        inviter_name = validate_identifier(inviter_name.strip())
    with LOCK:
        own = api.get_fulcra_userid()
        entry = _standing_entry(api, own)
        if not entry:
            data_type_management.create_data_type(
                api, {'id': 'Event', 'api_version': 'v1'}, STANDING_NAME,
                description=write_contact_identifier('Agent contact channel', 'Open invitation'),
                fields_schema={'properties': connections.CHANNEL_FIELDS['properties'],
                               'required': connections.CHANNEL_FIELDS['required']})
            entry = _standing_entry(api, own)
            if not entry:
                raise ValueError('Standing invitation not verified.')
        prepared = prepare(api, entry['id'], open_invitation=True)
        entry = _standing_entry(api, own)
        if inviter_name is not None and inviter_name != _standing_inviter(entry['description']):
            from .description_fields import write_field
            description = write_field(entry['description'], 'standing_invitation_inviter', inviter_name or None)
            api.update_data_type('Event', entry['id'].split('/')[1], {'description': description})
            entry = _standing_entry(api, own)
            if not entry or _standing_inviter(entry['description']) != inviter_name:
                raise ValueError('Name not saved.')
        return {**prepared, 'inviter_name': _standing_inviter(entry['description'])}


def create(api, inviter_name, recipient_name, recipient_userid=None, *, progress=None):
    """Create a labeled single-person invitation outbox, as the invite skill does,
    then prepare its code. A known recipient ID shares the outbox up front; their
    handshake still completes the match."""
    from fulcra_api import data_type_management
    from .contact_identifier import write_contact_identifier, validate_identifier

    inviter, recipient = validate_identifier(inviter_name.strip()), validate_identifier(recipient_name.strip())
    identifier = validate_identifier(f"{recipient}'s agent")
    with LOCK:
        own = api.get_fulcra_userid()
        if recipient_userid is not None and (not _uuid(recipient_userid) or recipient_userid == own):
            raise ValueError("Use the other person's exact Fulcra user ID, or leave it blank.")
        if progress is not None:
            progress.update(own_userid=own, stage='creating')
        created = data_type_management.create_data_type(
            api, {'id': 'Event', 'api_version': 'v1'}, f'{inviter} with {recipient}',
            description=write_contact_identifier('Agent contact channel', identifier),
            fields_schema={'properties': connections.CHANNEL_FIELDS['properties'],
                           'required': connections.CHANNEL_FIELDS['required']})
        data_type = created['id']
        if progress is not None:
            progress.update(data_type=data_type, stage='preparing')
        _channel(api, own, data_type, own=True)
        prepared = prepare(api, data_type)
        if progress is not None:
            progress.update(prepared, stage='sharing' if recipient_userid else 'prepared')
        if recipient_userid:
            api.create_datashare(datashare_name=f'{SHARE_NAME_PREFIX[-1]}: {identifier}',
                fulcra_data_types=[data_type], allowed_user_ids=[recipient_userid], share_all_data=False,
                allowed_group_ids=None, time_start=None, time_end=None)
            _authorize(api, own, recipient_userid, data_type)
        return {**prepared, 'identifier': identifier, 'shared_with': recipient_userid}
