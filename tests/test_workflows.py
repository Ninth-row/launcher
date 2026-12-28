"""The workflows are code too, and one of them broke on a space.

A shop probe was dispatched with `Lapangee, lavinoterie` in its "only" box.
probe.yml interpolated that straight into a shell command:

    [ -n "Lapangee, lavinoterie" ] && ARGS="$ARGS --only Lapangee, lavinoterie"
    python probe.py $ARGS
    probe.py: error: unrecognized arguments: lavinoterie

The space split one argument into two. On a public repo this shape is worse
than a bug -- anything a dispatcher types lands unquoted in a shell -- so the
rule is now enforced by a test rather than remembered: workflow inputs reach a
script through `env:`, quoted, never spliced into the command line.
"""
import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).parent.parent / ".github" / "workflows").glob("*.yml"))

# ${{ inputs.x }}, ${{ github.event.issue.body }}, and step outputs derived
# from either -- all of them are text somebody outside this repo can choose.
#
# github.* is in here too, and it was not: probe.yml spliced
# ${{ github.ref_name }} straight into a `git pull --rebase` in a job holding
# contents: write. A git ref may legally contain $, backticks, parentheses
# and semicolons, and ${{ }} is substitution before the shell parses -- so a
# branch named x$(...) is command execution. It needs push access, so it is
# defence in depth rather than a boundary, but it is exactly the shape this
# repo already decided to ban, and the old pattern could not see it.
UNTRUSTED_EXPRESSION = re.compile(r"\$\{\{\s*(inputs|github|steps)\b")


def run_blocks(path):
    """Every `run:` script in a workflow, with its step name."""
    doc = yaml.safe_load(path.read_text())
    for job in (doc.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            if "run" in step:
                yield step.get("name", "<unnamed>"), step["run"]


def test_workflows_exist():
    assert WORKFLOWS, "no workflows found -- this suite would pass vacuously"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_untrusted_expression_is_spliced_into_a_shell_command(path):
    """The rule that would have caught the probe bug before it shipped."""
    offenders = [
        (name, line.strip())
        for name, script in run_blocks(path)
        for line in script.splitlines()
        if UNTRUSTED_EXPRESSION.search(line)
    ]
    assert not offenders, (
        f"{path.name} splices a caller-controlled value into a shell command: "
        f"{offenders}. Pass it through env: and quote the variable instead."
    )


VARIABLE = re.compile(r"\$(?:\{)?([A-Z_][A-Z0-9_]*)")


def inside_double_quotes(line, index):
    """Whether `index` sits within a double-quoted span of `line`.

    Crude on purpose -- counting quotes is enough to tell `"$ONLY"` from
    `$ARGS`, and a shell parser here would be a second implementation of the
    thing being tested."""
    return line.count('"', 0, index) % 2 == 1


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_shell_variable_expansion_is_quoted(path):
    """`$ARGS` unquoted is what turned one argument into two."""
    offenders = []
    for name, script in run_blocks(path):
        for line in script.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            # An assignment's own left-hand side, and $(...) command
            # substitution, are not the expansions this is about.
            for match in VARIABLE.finditer(stripped):
                if inside_double_quotes(stripped, match.start()):
                    continue
                if f'"${{{match.group(1)}[@]}}"' in stripped:
                    continue
                if f'{match.group(1)}=' in stripped[:match.start()]:
                    continue
                offenders.append((name, stripped))
                break
    assert not offenders, (
        f"{path.name} expands a variable unquoted: {offenders}. "
        "Word-splitting a value somebody typed is what broke the probe."
    )


# Variables the runner provides, or that a script may set for itself.
RUNNER_PROVIDED = {
    "GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_PATH",
    "GITHUB_WORKSPACE", "GITHUB_TOKEN", "GITHUB_REF_NAME", "GITHUB_SHA",
    "HOME", "PATH", "RUNNER_TEMP", "RUNNER_OS", "CI",
}
ASSIGNED = re.compile(r"(?:^|\s|;)([A-Z_][A-Z0-9_]*)=|for\s+([A-Z_][A-Z0-9_]*)\s+in")


def step_env(job, step):
    """Names visible to a step: its own env plus the job's."""
    return set(step.get("env") or {}) | set(job.get("env") or {})


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_variable_a_script_reads_is_defined_for_that_step(path):
    """An env: block on the neighbouring step reads fine and expands to the
    empty string. `--kind ""` would have shipped exactly that way."""
    doc = yaml.safe_load(path.read_text())
    offenders = []
    for job in (doc.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            script = step.get("run")
            if not script:
                continue
            available = step_env(job, step) | RUNNER_PROVIDED
            for m in ASSIGNED.finditer(script):
                available.add(m.group(1) or m.group(2))
            for m in VARIABLE.finditer(script):
                if m.group(1) not in available:
                    offenders.append((step.get("name", "<unnamed>"), m.group(1)))
    assert not offenders, (
        f"{path.name} reads variables that step does not define: {sorted(set(offenders))}"
    )


def test_the_probe_passes_its_inputs_through_env():
    probe_yml = next(p for p in WORKFLOWS if p.name == "probe.yml")
    step = next(script for name, script in run_blocks(probe_yml) if "probe.py" in script)
    assert "--only" in step
    assert '"$ONLY"' in step or '"${ONLY}"' in step, \
        "the shop list must reach probe.py as one quoted argument"


def test_the_probe_saves_what_it_finds_by_default():
    """A read-only probe that discovers two working shops and commits nothing
    is the failure that left lavinoterie and pangee dark for three days. The
    common case -- "I added a shop, make it work" -- must be the default."""
    doc = yaml.safe_load(next(p for p in WORKFLOWS if p.name == "probe.yml").read_text())
    # YAML reads a bare `on:` key as the boolean True.
    triggers = doc.get("on") or doc[True]
    apply_input = triggers["workflow_dispatch"]["inputs"]["apply"]
    assert apply_input["default"] is True


def test_the_scraper_forces_a_report_only_for_a_dispatched_run():
    """The hourly schedule must stay quiet without news; a button press must
    not."""
    doc = yaml.safe_load(next(p for p in WORKFLOWS if p.name == "scraper.yml").read_text())
    env = next(s for s in doc["jobs"]["scrape"]["steps"]
               if s.get("name") == "Run scraper")["env"]
    assert "workflow_dispatch" in env["FORCE_REPORT"]
    assert "schedule" not in env["FORCE_REPORT"]


def _apply_config():
    return (Path(__file__).parent.parent / ".github" / "workflows"
            / "apply-config.yml")


def test_the_config_form_is_gated_on_the_author_real_permission():
    """apply-config.yml commits to main without a PR, so this gate is the only
    thing between a stranger's issue and the default branch.

    It asks GitHub what the author may actually *do* here. It must never go
    back to author_association, which is a visibility rather than a
    permission: on an org-owned repo a member whose org membership is private
    is reported CONTRIBUTOR or NONE, so an OWNER-or-MEMBER test locks out an
    admin. This project moved to an org and every run of this workflow
    concluded "skipped" from then on, which posts no comment and shows no red
    tick, so five correctly-filled forms were lost in silence."""
    doc = yaml.safe_load(_apply_config().read_text())
    step = doc["jobs"]["apply"]["steps"][0]
    assert step["id"] == "authz", "the permission check must be the first step"
    script = step["with"]["script"]
    assert "getCollaboratorPermissionLevel" in script
    assert "core.setFailed" in script, "an unauthorised author must fail the job"
    gate = _apply_config().read_text()
    gate = gate[gate.index("if: >"):gate.index("runs-on")]
    assert "author_association" not in gate, (
        "author_association is a profile visibility, not a permission")
    # Never a name: no identity is embedded in this project.
    assert "github.event.issue.user.login ==" not in gate


def test_the_gate_admits_no_one_else():
    """Plain write is deliberately out -- someone given push access to help is
    not someone who should be able to drive an unreviewed commit to main from
    an issue form. read and triage are strangers for this purpose."""
    doc = yaml.safe_load(_apply_config().read_text())
    script = doc["jobs"]["apply"]["steps"][0]["with"]["script"]
    allowed = script[script.index("includes(level)") - 60:
                     script.index("includes(level)")]
    assert "'admin'" in allowed
    for role in ("'write'", "'triage'", "'read'", "'none'"):
        assert role not in allowed, f"{role} can drive a commit to main"


def test_an_unauthorised_form_is_refused_out_loud():
    """The bug this replaces was silent: a skipped job comments nothing. A
    refusal now says so on the issue, and the generic failure reporter stands
    down so one refusal is one comment."""
    doc = yaml.safe_load(_apply_config().read_text())
    steps = doc["jobs"]["apply"]["steps"]
    assert "createComment" in steps[0]["with"]["script"]
    reporter = next(s for s in steps if s.get("name") == "Report failure on the issue")
    assert "steps.authz.outcome != 'failure'" in reporter["if"]


# --- the probe must not throw away what it has already observed ------------
#
# Probe run 32268240645 died on a tracker.html rebase conflict after it had
# fetched and parsed, losing every observation; the fix covered tracker.html
# alone. On 2026-11-01 run 41322751174 died the same death on
# tests/fixtures/oenovinia.html -- two probes of one shop in the same minute,
# each holding its own real capture of a page that differs per request. Same
# failure, different generated file. Everything this job commits other than
# scraper.py is derived from an observation and has one correct resolution.

PROBE = Path(__file__).parent.parent / ".github" / "workflows" / "probe.yml"

RECOVERABLE = ["tracker.html", "tests/fixtures/", "probe_pages/"]


@pytest.mark.parametrize("path", RECOVERABLE)
def test_the_probe_can_resolve_a_conflict_in_what_it_generates(path):
    body = PROBE.read_text()
    assert path in body, (
        f"{path} is committed by the probe and generated from an observation, "
        "so a rebase conflict there must be resolvable -- otherwise a run "
        "that already fetched and parsed exits 1 and loses everything"
    )


def test_the_probe_still_fails_loudly_on_a_real_conflict():
    """scraper.py holds each shop's platform and verified flag. A conflict
    there is a genuine disagreement about config and must never be
    auto-resolved to either side."""
    body = PROBE.read_text()

    guard = re.search(r"unresolvable=.*", body)
    assert guard, "the conflict guard is gone"
    assert "scraper.py" not in guard.group(0)
    # The run still dies on anything outside the generated set.
    assert "git rebase --abort" in body and "exit 1" in body


def test_the_probe_does_not_race_itself():
    """Two concurrent probes of the same shop is what caused the conflict in
    the first place, and that race is entirely ours to avoid. A probe that
    has already fetched must still be allowed to finish, so the group must
    not cancel in progress."""
    spec = yaml.safe_load(PROBE.read_text())

    assert spec.get("concurrency", {}).get("group")
    assert spec["concurrency"].get("cancel-in-progress") is False


def test_the_pool_flush_may_delete_nothing_but_the_pool():
    """`observations.json` is the only state file a flush may remove.

    The four state files share one cache entry, and three of them cannot be
    rebuilt. seen.json decides what has already been alerted: deleting it
    re-alerts every bottle and then silences each for 30 days, and the hot
    pass depends on it outright because it alerts on URLs *absent* from that
    file. watchlist.json is the only record of the URLs we care about, and
    totals.json is what lets a sweep of a stated-total shop cost one request.
    The pool is the one piece of state a run rebuilds by itself, which is what
    makes it the only one safe to discard.

    The rule is asserted against whatever the step runs, rather than against
    the step's current text, so a later rewrite of the command still has to
    obey it.
    """
    workflow = yaml.safe_load(
        (Path(__file__).parent.parent / ".github" / "workflows"
         / "scraper.yml").read_text())
    steps = [s for job in workflow["jobs"].values() for s in job.get("steps", [])]
    flush = [s for s in steps if "flush" in (s.get("name", "")).lower()]
    assert len(flush) == 1, "expected exactly one flush step"

    script = flush[0].get("run", "")
    removed = set(re.findall(r"rm\s+(?:-\w+\s+)*([\w./]+\.json)", script))
    assert removed == {"observations.json"}, (
        f"the flush step removes {sorted(removed)}; only observations.json "
        f"may ever be deleted by it")
    for protected in ("seen.json", "watchlist.json", "totals.json"):
        assert protected not in script, (
            f"{protected} is named in the flush step and cannot be rebuilt")


def test_the_pool_flush_only_happens_when_a_human_asks():
    """It is a `workflow_dispatch` input, and it gates on that input.

    A flush on the schedule would discard the pool every two hours, which is
    a permanent NOREF for every bottle seen at one shop -- silent, because an
    empty pool is a valid state and the run stays green.
    """
    workflow = yaml.safe_load(
        (Path(__file__).parent.parent / ".github" / "workflows"
         / "scraper.yml").read_text())
    inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert "flush_observations" in inputs
    assert inputs["flush_observations"]["default"] is False

    steps = [s for job in workflow["jobs"].values() for s in job.get("steps", [])]
    flush = [s for s in steps if "flush" in (s.get("name", "")).lower()][0]
    assert "flush_observations" in str(flush.get("if", "")), (
        "the flush step must be gated on its own dispatch input")


def test_a_dry_run_can_never_flush_the_pool():
    """A dry run changes no state, and this is state it cannot put back.

    `main()` saves the pool only under `not DRY_RUN and not HOT`
    (scraper.py), so a flush that fired on a dry run would delete
    observations.json and write nothing in its place -- the pool empty until
    some later real pass happened to rebuild it. Every other write in this
    system is already withheld on a dry run, and the one a human presses
    "dry" on must not be the one that discards 180 days of observations.

    Both the step's condition and the variable its script reads are checked:
    gating only the `if` would still leave a FLUSH of "1" for any later
    rewrite to act on.
    """
    workflow = yaml.safe_load(
        (Path(__file__).parent.parent / ".github" / "workflows"
         / "scraper.yml").read_text())
    steps = [s for job in workflow["jobs"].values() for s in job.get("steps", [])]
    flush = [s for s in steps if "flush" in (s.get("name", "")).lower()][0]

    condition = str(flush.get("if", ""))
    assert "dry_run" in condition, (
        f"the flush step runs on a dry run: if: {condition!r}")
    assert "!inputs.dry_run" in condition.replace(" ", ""), (
        f"the flush step must require dry_run to be false: {condition!r}")

    env = " ".join(str(v) for v in (flush.get("env") or {}).values())
    assert "dry_run" in env, (
        "the variable the flush script reads is set without regard to "
        "dry_run, so it still says to flush on a dry run")


# --- the relay and the board -------------------------------------------------

def _workflow(name):
    return yaml.safe_load((PROBE.parent / name).read_text())


def test_the_relay_is_off_until_it_is_switched_on():
    assert "vars.SWEEP_RELAY == 'on'" in _workflow("relay.yml")["jobs"]["check"]["if"]
    assert "vars.SWEEP_RELAY == 'on'" in _workflow("scraper.yml")["jobs"]["relay"]["if"]


def test_the_relay_never_runs_without_a_wait_between_links():
    """It dispatches itself, so without the timer it is a loop that crawls
    every shop back to back. The job that dispatches must sit behind the timer
    and behind the step that proved the timer exists."""
    relay = _workflow("relay.yml")["jobs"]
    dispatching = [n for n, j in relay.items()
                   if any("workflow run" in s.get("run", "") for s in j["steps"])]
    assert dispatching == ["sweep"]
    sweep = relay["sweep"]
    assert sweep["environment"]["name"] == "sweep-timer"
    assert sweep["needs"] == "check"
    assert "needs.check.outputs.ready == 'yes'" in sweep["if"]


def test_a_relayed_sweep_does_not_count_as_a_human_pressing_the_button():
    """The relay dispatches, and a dispatched run emails even with nothing
    new. Unattended, that would be an empty email every half hour."""
    run = next(s for s in _workflow("hot.yml")["jobs"]["hot"]["steps"]
               if "scraper.py" in s.get("run", ""))
    assert "!inputs.unattended" in run["env"]["FORCE_REPORT"]
    starts = _workflow("relay.yml")["jobs"]["sweep"]["steps"][0]["run"]
    assert "unattended=true" in starts


@pytest.mark.parametrize("name", ["scraper.yml", "hot.yml"])
def test_the_ledger_has_a_cache_entry_of_its_own(name):
    paths = [s["with"]["path"].split() for job in _workflow(name)["jobs"].values()
             for s in job.get("steps", []) if "actions/cache@" in s.get("uses", "")]
    assert ["ledger.json"] in paths


@pytest.mark.parametrize("name", ["scraper.yml", "hot.yml"])
def test_the_job_that_reads_shops_still_cannot_write_to_the_repository(name):
    doc = _workflow(name)
    assert doc["permissions"] == {"contents": "read"}
    for job in doc["jobs"].values():
        if any("scraper.py" in s.get("run", "") for s in job.get("steps", [])):
            assert "permissions" not in job


@pytest.mark.parametrize("name", ["scraper.yml", "hot.yml"])
def test_a_sealed_run_leaves_no_readable_copy(name):
    for job in _workflow(name)["jobs"].values():
        for step in job.get("steps", []):
            if "hits.json" in str((step.get("with") or {}).get("path", "")):
                assert "steps.board.outputs.readable == 'yes'" in step["if"]


@pytest.mark.parametrize("name", ["scraper.yml", "hot.yml"])
def test_results_are_readable_only_when_no_passphrase_was_set(name):
    """Runs of 2026-12-27 had a passphrase too short to seal with. "No sealed
    board" was the test for publishing the plain rows, so asking for privacy
    and getting it wrong published everything."""
    body = (PROBE.parent / name).read_text()
    steps = [s for job in yaml.safe_load(body)["jobs"].values()
             for s in job.get("steps", [])]
    plain = [s for s in steps if "upload-artifact" in s.get("uses", "")
             and "hits.json" in s["with"]["path"]]
    assert len(plain) == 1
    assert "outputs.readable == 'yes'" in plain[0]["if"]
    look = next(s for s in steps if s.get("id") == "board")
    assert "secrets.SITE_PASSPHRASE != ''" in look["env"]["WANTS_SEAL"]


@pytest.mark.parametrize("name", ["scraper.yml", "hot.yml"])
def test_a_price_list_that_cannot_be_fetched_is_not_taken_for_none(name):
    """No list and a list that would not come look the same from the inbox."""
    script = dict(run_blocks(WORKFLOWS[0].parent / name))["Fetch the price list"]
    assert script.count("echo '{}' > limits.enc.json") == 2


def test_the_job_that_stores_the_price_list_never_prints_it():
    path = WORKFLOWS[0].parent / "save-cutoffs.yml"
    text = path.read_text()
    assert "inputs.sealed" not in text and "GITHUB_EVENT_PATH" in text
    # board is force-replaced by every sweep, so a list there would not last.
    assert "HEAD:refs/heads/limits" in text and "heads/board" not in text


def run_the_check(tmp_path, sealed):
    import json, os, subprocess  # noqa: E401
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": {"sealed": sealed}}))
    script = dict(run_blocks(WORKFLOWS[0].parent / "save-cutoffs.yml"))["Check that it is a sealed list"]
    done = subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True, env={
        **os.environ, "GITHUB_EVENT_PATH": str(event), "RUNNER_TEMP": str(tmp_path)})
    out = tmp_path / "limits.enc.json"
    return done.returncode == 0 and json.loads(out.read_text())


def test_only_a_sealed_list_is_stored(tmp_path):
    import json

    import board
    box = board.seal({"entries": []}, "correct-horse-battery-staple")
    assert run_the_check(tmp_path, json.dumps({**box, "extra": "readable"})) == box
    (tmp_path / "limits.enc.json").unlink()
    for bad in ("{}", "hello", json.dumps({**box, "data": "not base64!"}),
                json.dumps({**box, "iterations": 1})):
        assert run_the_check(tmp_path, bad) is False
