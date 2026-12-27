"""What the owner would pay, the phone alert, and a log anyone can read."""
import notify
import nudge
import worth

TOPIC = "a-topic-nobody-will-guess-9341"


def test_a_faulty_private_entry_is_counted_and_never_quoted():
    entries, problems = worth.load_private(
        "- {producer: Secret Grower, cuvee: hidden wine, max: 90}\n"
        "- {producer: Secret Grower, cuvee: hidden wine, max: cheap}\n- nonsense")
    assert [e["max"] for e in entries] == [90]
    assert len(problems) == 2
    assert not any("Secret" in p or "hidden" in p or "cheap" in p for p in problems)
    # The parser's own complaint quotes the line it tripped on.
    _, problems = worth.load_private("- {producer: Secret Grower")
    assert problems and "Secret" not in problems[0]
    assert worth.load_private("") == ([], [])


def test_a_limit_is_for_one_bottle_size_and_converts():
    me = worth.identity("Poulsard 2018 Magnum", "X", size_ml=1500)
    entry = [{"producer": "X", "cuvee": "poulsard", "max": 100}]
    assert worth.limit_for(me, entry, {750: 1.0, 1500: 2.3}) == 230
    # A limit alone says nothing about auctions.
    assert worth.auction_for(me, entry, {}) is None


def hit(**more):
    return {"shop": "s", "url": "https://s.test/1", "producer": "P", "title": "Wine 2020",
            "price": 90, "classification": "FAIR", **more}


def test_under_the_limit_leads_the_email_and_is_said_once():
    wanted, deal = hit(wanted=True), hit(url="https://s.test/2", classification="DEAL")
    assert notify.order_hits([deal, wanted])[0] is wanted
    alerting, state = notify.select_alerts([hit()])
    assert alerting[0]["alert_reason"] == "new"
    alerting, state = notify.select_alerts([wanted], state)
    assert alerting[0]["alert_reason"] == "wanted"
    assert notify.select_alerts([hit(wanted=True)], state)[0] == []
    # A line that never alerts does not start to because a limit was typed.
    assert notify.section_of(hit(wanted=True, alertable=False)) == "FAIR"


class Sent:
    def __init__(self):
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        return self

    __enter__ = lambda self: self
    __exit__ = lambda self, *a: False


def test_the_phone_alert_says_that_and_never_what(monkeypatch):
    out = Sent()
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    assert nudge.send(2, out) is None
    monkeypatch.setenv("NTFY_TOPIC", TOPIC)
    assert nudge.send(0, out) is None and not out.requests
    line = nudge.send(2, out)
    request = out.requests[0]
    assert request.data == b"2 bottles on your board cannot wait."
    assert {k.lower() for k in request.headers} <= {"priority"}
    assert TOPIC not in line


def test_a_phone_alert_that_fails_costs_nothing_and_keeps_its_topic(monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", TOPIC)

    def broken(request, timeout):
        raise OSError(request.full_url)

    assert TOPIC not in nudge.send(1, broken)
    monkeypatch.setenv("NTFY_TOPIC", "wine")
    assert "not sent" in nudge.send(1, broken) and "wine" not in nudge.send(1, broken)


def test_the_alert_follows_an_email_that_went_out(tmp_path, monkeypatch):
    rung = []
    monkeypatch.setattr(nudge, "send", lambda n: rung.append(n))
    monkeypatch.setattr(notify, "send_email", lambda *a, **k: None)
    paths = dict(state_path=tmp_path / "s.json", hits_path=tmp_path / "h.json")
    notify.run_digest([hit(wanted=True), hit(url="https://s.test/2")], **paths)
    assert rung == [1]
    notify.run_digest([hit(url="https://s.test/3", wanted=True)], dry_run=True, **paths)
    assert rung == [1]


def test_a_dry_run_prints_no_wine_once_there_is_a_passphrase(tmp_path, monkeypatch, capsys):
    paths = dict(state_path=tmp_path / "s.json", hits_path=tmp_path / "h.json")
    monkeypatch.setenv("SITE_PASSPHRASE", "correct-horse-battery-staple")
    notify.run_digest([hit(title="Hidden Wine 2020")], dry_run=True, **paths)
    said = capsys.readouterr().out
    assert "Hidden" not in said and "1 row(s)" in said
