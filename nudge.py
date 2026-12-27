"""A sound on the phone for the few finds that cannot wait for the inbox.

Off unless the secret NTFY_TOPIC is set. It goes through ntfy.sh, where a
topic is public and its name is the only password, so the message says that
there is something to look at and never what: no wine, no shop, no price, and
no link, because the board's address says whose it is.

It follows the email and never replaces it. A failure is one line in the log
that does not repeat the topic.
"""
import os
import re
import urllib.request

SERVER = "https://ntfy.sh/"
# Anyone may listen to a topic they can guess.
TOPIC = re.compile(r"[A-Za-z0-9_-]{20,64}\Z")


def message(count):
    return ("A bottle on your board cannot wait." if count == 1 else
            f"{count} bottles on your board cannot wait.")


def send(count, opener=urllib.request.urlopen):
    """One line for the log, or None when there was nothing to do."""
    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    if not topic or not count:
        return None
    if not TOPIC.match(topic):
        return ("Phone alert: not sent. NTFY_TOPIC must be 20 to 64 letters, "
                "digits, - or _, so that nobody can guess it.")
    request = urllib.request.Request(SERVER + topic, data=message(count).encode(),
                                     headers={"Priority": "high"}, method="POST")
    try:
        with opener(request, timeout=15):
            return "Phone alert: sent."
    except Exception as e:
        # The type alone. The message of a URLError can carry the address.
        return f"Phone alert: failed ({type(e).__name__}). The email was sent."
