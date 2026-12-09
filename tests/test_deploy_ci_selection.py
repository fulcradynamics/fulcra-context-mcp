"""Exercise the deployment workflow's actual jq selector with unordered API pages."""

import json
from pathlib import Path
import re
import subprocess

import pytest

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/deploy.yml"


def run(number, conclusion: str | None = "success", status="completed"):
    return {
        "run_number": number,
        "conclusion": conclusion,
        "status": status,
        "created_at": "2026-12-09T22:53:33Z",
    }


@pytest.mark.parametrize(
    "pages,expected",
    [
        ([[run(10, "cancelled"), run(11)]], "success"),
        ([[run(11), run(10, "cancelled")]], "success"),
        ([[run(10)], [run(11, "failure")]], "failure"),
        ([[run(10)], [run(11, None, "in_progress")]], "in_progress"),
        ([[run(10)], [run(11, "cancelled")]], "cancelled"),
        ([[]], "missing"),
    ],
)
def test_deploy_selects_newest_run_before_checking_status(pages, expected):
    text = WORKFLOW.read_text()
    block = re.search(r'result="\$\(gh api .*?\)"', text, re.S)
    assert block is not None
    selector = re.search(r"(?:--jq|jq -sr) '([^']+)'", block.group())
    assert selector is not None
    responses = [{"workflow_runs": runs} for runs in pages]
    slurp = "jq -sr" in block.group()
    payload = (
        "\n".join(json.dumps(page) for page in responses)
        if slurp
        else json.dumps(responses[0])
    )
    result = subprocess.run(
        ["jq", "-sr" if slurp else "-r", selector.group(1)],
        input=payload,
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout.strip() == expected


def test_deploy_rejects_incomplete_api_results(tmp_path):
    import os
    import yaml

    workflow = yaml.safe_load(WORKFLOW.read_text())
    script = next(
        step["run"]
        for step in workflow["jobs"]["deploy"]["steps"]
        if step.get("id") == "ci"
    )
    fake_gh = """gh() {
      if [[ "$*" == *pulls/* ]]; then
        printf 'test-head\\n'
      else
        printf '%s\\n' '{"workflow_runs":[{"run_number":1,"conclusion":"success"}]}'
        return 1
      fi
    }
    """
    result = subprocess.run(
        ["bash", "-e", "-c", fake_gh + script],
        env={
            **os.environ,
            "GITHUB_REPOSITORY": "owner/repo",
            "PR_NUMBER": "178",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
        },
        text=True,
        capture_output=True,
    )
    assert result.returncode != 0
