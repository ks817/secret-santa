import base64
import hmac
import html
import json
import random
import re
from datetime import datetime
from email.headerregistry import Address
from email.message import EmailMessage
from urllib.parse import quote

import pandas as pd
import streamlit as st
from cryptography.fernet import Fernet, InvalidToken
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials

st.set_page_config(page_title="Secret Santa", page_icon="🎄", layout="wide")

# ---------------------------------------------------------------------------
# Things you can change
# ---------------------------------------------------------------------------
SUBJECT = "🎅 Your Secret Santa match is ready!"

# Google Doc with everyone's wishlists (set sharing to "Anyone with the link can view").
# It's shown on the reveal page. Leave as "" to hide it.
WISHLIST_URL = "https://docs.google.com/document/d/1bNuXdc9QzIt57mZhElrP2xzk-iaG6WS608e5Fr3WlNY/edit?usp=sharing"
WISHLIST_LINK_TEXT = "'s wishlist"   # shown right after the receiver's name, e.g. "Bob's wishlist"

# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------
if "people" not in st.session_state:
    st.session_state.people = pd.DataFrame({"Name": ["", "", ""], "Email": ["", "", ""]})
if "matches" not in st.session_state:
    st.session_state.matches = None      # {giver: receiver}
if "emails" not in st.session_state:
    st.session_state.emails = None       # {name: email}, frozen at match time
if "sent" not in st.session_state:
    st.session_state.sent = {}           # {giver: "sent" | error text}
if "organizer_ok" not in st.session_state:
    st.session_state.organizer_ok = False


# ---------------------------------------------------------------------------
# Settings from secrets
# ---------------------------------------------------------------------------
def app_setting(key):
    try:
        return st.secrets["app"][key]
    except (KeyError, FileNotFoundError):
        return None


# ---------------------------------------------------------------------------
# Reveal links
#
# Each link carries that person's match ENCRYPTED with your secret_key. Nothing is
# stored on a server (so links keep working after the app restarts), and the email
# itself never contains the match, so your Sent folder doesn't spoil anything.
# ---------------------------------------------------------------------------
def fernet():
    key = app_setting("secret_key")
    return Fernet(key.encode()) if key else None


def make_reveal_link(giver, receiver):
    token = fernet().encrypt(json.dumps({"g": giver, "r": receiver}).encode()).decode()
    return f'{app_setting("url").rstrip("/")}/?reveal={quote(token)}'


def read_reveal_token(token):
    try:
        data = json.loads(fernet().decrypt(token.encode()))
        return data["g"], data["r"]
    except (InvalidToken, ValueError, KeyError, TypeError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_email(raw):
    """Trim and lowercase an email address, or return None if it doesn't look valid."""
    if raw is None:
        return None
    raw = str(raw).strip().lower()
    return raw if EMAIL_RE.match(raw) else None


def clean_people(df):
    """Validate the table. Returns (list of (name, email), list of error strings)."""
    people, errors, seen = [], [], set()
    for i, row in df.iterrows():
        name = str(row.get("Name") or "").strip()
        raw_email = str(row.get("Email") or "").strip()
        if not name and not raw_email:
            continue  # blank row, ignore
        if not name:
            errors.append(f"Row {i + 1}: email {raw_email} has no name.")
            continue
        if name.lower() in seen:
            errors.append(f"'{name}' is listed twice. Use unique names (e.g. add a last initial).")
            continue
        seen.add(name.lower())
        email = normalize_email(raw_email)
        if not email:
            errors.append(f"'{name}': '{raw_email or '(blank)'}' isn't a valid email address.")
            continue
        people.append((name, email))
    if not errors and len(people) < 2:
        errors.append("Add at least 2 people.")
    return people, errors


def match_secret_santa(names):
    """Shuffle everyone into one big circle; each person gives to the next.

    Always valid on the first try: nobody can draw themselves, everybody gives
    exactly once and receives exactly once.
    """
    order = list(names)
    random.shuffle(order)
    return {order[i]: order[(i + 1) % len(order)] for i in range(len(order))}


def links_csv(matches, emails):
    """Backup of everyone's reveal links (no names of who-gets-who, so no spoilers)."""
    df = pd.DataFrame(
        [(g, emails.get(g, ""), make_reveal_link(g, r)) for g, r in matches.items()],
        columns=["Name", "Email", "Reveal link"],
    )
    return df.to_csv(index=False).encode("utf-8")


def build_message(giver, link):
    """Plain-text version (shown by email apps that don't do HTML)."""
    return (
        f"Ho Ho Ho {giver}! 🎅\n\n"
        "Your Secret Santa match is ready. Open this link to find out who you're shopping for:\n"
        f"{link}\n\n"
        "Remember to keep it a secret and have fun shopping! 🎁\n\n"
        "Happy Holidays! ✨"
    )


def build_html_message(giver, link):
    """HTML version, with a big clickable button instead of a long URL."""
    g = html.escape(giver)
    return f"""\
<html><body style="font-family: sans-serif; font-size: 16px;">
  <p>Ho Ho Ho {g}! 🎅</p>
  <p>Your Secret Santa match is ready. Click below to find out who you're shopping for:</p>
  <p><a href="{html.escape(link, quote=True)}"
        style="display:inline-block;padding:12px 22px;background:#FBD30C;color:#081430;
               text-decoration:none;border-radius:10px;font-weight:bold;">Reveal my match 🎁</a></p>
  <p>Remember to keep it a secret and have fun shopping! 🎁</p>
  <p>Happy Holidays! ✨</p>
</body></html>
"""


# ---------------------------------------------------------------------------
# Gmail (send-only)
# ---------------------------------------------------------------------------
GMAIL_SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"


def get_gmail_session():
    """Gmail session that can ONLY send mail (gmail.send scope, from authorize_gmail.py).

    No password is stored, the app can't read your inbox, and you can revoke access
    any time at https://myaccount.google.com/permissions
    """
    try:
        cfg = st.secrets["gmail"]
        creds = Credentials(
            token=None,
            refresh_token=cfg["refresh_token"],
            client_id=cfg["client_id"],
            client_secret=cfg["client_secret"],
            token_uri="https://oauth2.googleapis.com/token",
        )
        # Address() encodes emoji/accents in the display name correctly.
        sender = Address(display_name=cfg.get("sender_name", "Secret Santa 🎅"), addr_spec=cfg["address"])
    except (KeyError, FileNotFoundError) as e:
        return None, None, f"Gmail secrets are missing ({e}). See SETUP.md."
    return AuthorizedSession(creds), sender, None


def send_emails(givers):
    session, sender, err = get_gmail_session()
    if err:
        st.error(err)
        return
    progress = st.progress(0.0, text="Sending...")
    try:
        for n, giver in enumerate(givers, start=1):
            link = make_reveal_link(giver, st.session_state.matches[giver])
            msg = EmailMessage()
            msg["Subject"] = SUBJECT
            msg["From"] = sender
            msg["To"] = st.session_state.emails[giver]
            msg.set_content(build_message(giver, link))
            msg.add_alternative(build_html_message(giver, link), subtype="html")
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            try:
                r = session.post(GMAIL_SEND_URL, json={"raw": raw}, timeout=30)
                if r.ok:
                    st.session_state.sent[giver] = "sent"
                else:
                    detail = r.json().get("error", {}).get("message", r.text)
                    st.session_state.sent[giver] = f"Gmail error {r.status_code}: {detail}"
            except Exception as e:
                st.session_state.sent[giver] = str(e)
            progress.progress(n / len(givers), text=f"Sent {n} of {len(givers)}")
    except Exception as e:  # e.g. refresh token expired or revoked
        st.error(
            f"Couldn't sign in to Gmail: {e}. Run authorize_gmail.py again to get a new "
            "refresh token (see SETUP.md)."
        )
    finally:
        progress.empty()


def gold_box(text, size=20, sub=None):
    sub_html = (
        f'<p style="color:#FBD30C;font-size:15px;margin:8px 0 0;opacity:.85;">{sub}</p>'
        if sub else ""
    )
    st.markdown(
        f"""
        <div style="text-align:center;padding:18px;background-color:rgba(8,20,48,0.7);
                    border:2px solid #FBD30C;border-radius:15px;margin:20px 0;">
            <p style="color:#FBD30C;font-size:{size}px;font-family:sans-serif;margin:0;">{text}</p>
            {sub_html}
        </div>
        """,
        unsafe_allow_html=True,
    )


# ---------------------------------------------------------------------------
# Title and styling (kept from the original)
# ---------------------------------------------------------------------------
st.markdown(
    '<link href="https://fonts.googleapis.com/css2?family=Great+Vibes&display=swap" rel="stylesheet">',
    unsafe_allow_html=True,
)
st.markdown(
    """
    <style>
        @keyframes snow {
            0%   { text-shadow: 2px 2px 4px #c3b37f, 0 0 5px white, 0 0 10px white; }
            50%  { text-shadow: 2px 2px 4px #c3b37f, 0 0 15px white, 0 0 20px white, 0 0 30px white; }
            100% { text-shadow: 2px 2px 4px #c3b37f, 0 0 5px white, 0 0 10px white; }
        }
        .snow-title:hover { animation: snow 2s infinite; cursor: pointer; }

        .stApp { background-color: #081430; }
        .stApp::before {
            content: ""; position: fixed; inset: 0;
            background-image: url('https://images.unsplash.com/photo-1732559336539-7bc2c6388a22?q=80&w=2670&auto=format&fit=crop&ixlib=rb-4.0.3&ixid=M3wxMjA3fDB8MHxwaG90by1wYWdlfHx8fGVufDB8fHx8fA%3D%3D');
            background-size: cover; background-position: top center; background-repeat: no-repeat;
            opacity: 0.4; z-index: 0; pointer-events: none;
        }
        .stApp::after {
            content: ""; position: fixed; inset: 0;
            background: linear-gradient(to bottom, #081430 0%, rgba(8,20,48,0.8) 20%,
                                        rgba(8,20,48,0.6) 40%, rgba(8,20,48,0.4) 60%);
            z-index: 0; pointer-events: none;
        }
        [data-testid="stAppViewContainer"] > * { position: relative; z-index: 1; }
        .stMarkdown, .stButton, div[data-testid="stExpander"] { background-color: transparent !important; }
        div[data-testid="stExpander"] details {
            background-color: rgba(8,20,48,0.7); border: 1px solid #FBD30C; border-radius: 10px;
        }
        .match-row {
            padding: 10px; background-color: rgba(8,20,48,0.5); border: 1px solid #FBD30C;
            border-radius: 10px; margin: 8px 0; text-align: center; color: #FBD30C;
        }
    </style>

    <h1 class='snow-title' style='text-align:center;font-family:"Great Vibes",cursive;
        color:#FBD30C;font-size:60px;font-weight:100;'>Secret Santa🎄</h1>
    """,
    unsafe_allow_html=True,
)



# ===========================================================================
# REVEAL PAGE: what a friend sees when they open their link
# ===========================================================================
token = st.query_params.get("reveal")
if token:
    _, col, _ = st.columns([1, 2, 1])
    with col:
        result = read_reveal_token(token) if fernet() else None
        if not result:
            gold_box("Hmm, this link doesn't look right 🤔",
                     sub="Make sure you copied the whole link from your email, or ask the organizer.")
            st.stop()
        giver, receiver = result
        gold_box(f"Ho Ho Ho, {html.escape(giver)}! 🎅", size=26,
                 sub="Make sure nobody is looking over your shoulder...")
        if st.button("Reveal my match 🎁", type="primary", width="stretch"):
            st.session_state.revealed = True
            st.snow()
        if st.session_state.get("revealed"):
            r = html.escape(receiver)
            wishlist = (
                f'<p style="color:#FBD30C;font-size:18px;margin:14px 0 0;">Check out '
                f'<a href="{html.escape(WISHLIST_URL, quote=True)}" target="_blank" '
                f'style="color:#FBD30C;text-decoration:underline;">{r}{html.escape(WISHLIST_LINK_TEXT)}</a> 📝</p>'
                if WISHLIST_URL else ""
            )
            st.markdown(
                f"""
                <div style="text-align:center;padding:26px;background-color:rgba(8,20,48,0.8);
                            border:2px solid #FBD30C;border-radius:15px;margin:20px 0;">
                    <p style="color:#FBD30C;font-size:18px;margin:0;">You are the Secret Santa for</p>
                    <p style="color:#FBD30C;font-family:'Great Vibes',cursive;font-size:56px;margin:6px 0;">{r}</p>
                    {wishlist}
                    <p style="color:#FBD30C;font-size:16px;margin:14px 0 0;">Shhh, keep it a secret! 🤫</p>
                </div>
                """,
                unsafe_allow_html=True,
            )
    st.stop()


# ===========================================================================
# ORGANIZER PAGE (password protected, so random visitors can't send emails)
# ===========================================================================
_, col, _ = st.columns([1, 2, 1])

with col:
    missing = [k for k in ("url", "secret_key", "organizer_password") if not app_setting(k)]
    if missing:
        st.error(f"Missing in secrets under [app]: {', '.join(missing)}. See SETUP.md.")
        st.stop()

    if not st.session_state.organizer_ok:
        gold_box("Organizer login 🔐")
        pw = st.text_input("Organizer password", type="password")
        if pw:
            if hmac.compare_digest(pw, app_setting("organizer_password")):
                st.session_state.organizer_ok = True
                st.rerun()
            st.error("Wrong password.")
        st.stop()

    # -----------------------------------------------------------------------
    # Step 1: everyone's name + email in one table
    # -----------------------------------------------------------------------
    gold_box(
        "Enter your friends' names and email addresses",
        sub="Click the empty bottom row to add more people.",
    )

    edited = st.data_editor(
        st.session_state.people,
        num_rows="dynamic",
        width="stretch",
        hide_index=True,
        key="people_editor",
        column_config={
            "Name": st.column_config.TextColumn("Name", required=True),
            "Email": st.column_config.TextColumn("Email", required=True),
        },
    )

    people, errors = clean_people(edited)

    # -----------------------------------------------------------------------
    # Step 2: match
    # -----------------------------------------------------------------------
    if st.button("Match Secret Santas! ✨", type="primary", width="stretch"):
        if errors:
            for e in errors:
                st.error(e)
        else:
            st.session_state.emails = dict(people)
            st.session_state.matches = match_secret_santa(st.session_state.emails.keys())
            st.session_state.sent = {}
            st.snow()

    # -----------------------------------------------------------------------
    # Everything below lives OUTSIDE the button block, so it survives reruns
    # -----------------------------------------------------------------------
    matches = st.session_state.matches
    if matches:
        gold_box(f"🎄 {len(matches)} Secret Santas matched! 🎁", size=22)

        with st.expander("👀 Peek at the matches (spoilers!)"):
            for giver, receiver in matches.items():
                st.markdown(
                    f'<div class="match-row">{html.escape(giver)} → {html.escape(receiver)}</div>',
                    unsafe_allow_html=True,
                )

        st.download_button(
            "Save everyone's reveal links (CSV) 💾",
            help="In case someone loses their email. The file has links, not matches, so it won't spoil you.",
            data=links_csv(matches, st.session_state.emails),
            file_name=f"secret_santa_links_{datetime.now():%Y-%m-%d_%H-%M-%S}.csv",
            mime="text/csv",
            width="stretch",
        )

        # -------------------------------------------------------------------
        # Step 3: email everyone
        # -------------------------------------------------------------------
        st.write("---")
        with st.expander("Preview the email"):
            st.markdown(f"**Subject:** {SUBJECT}")
            g = next(iter(matches))
            st.html(build_html_message(g, "#"))
            st.caption("The button opens a page that shows only that person's match.")

        # If the list changes after matching, the old matches are stale.
        stale = dict(people) != st.session_state.emails
        if stale:
            st.warning("You changed the list after matching. Click Match again before sending.")
        confirm = st.checkbox(f"Yes, email all {len(matches)} people their reveal link")

        if st.button(
            "Send Emails 📧",
            type="primary",
            width="stretch",
            disabled=not confirm or stale,
        ):
            send_emails(list(matches))

        failed = [g for g, s in st.session_state.sent.items() if s != "sent"]
        if st.session_state.sent:
            ok = len(st.session_state.sent) - len(failed)
            if ok:
                st.success(f"Sent {ok} of {len(matches)} emails! 🎄")
                st.caption("The emails only contain links, so your Sent folder won't spoil anything.")
            for g in failed:
                st.error(f"Couldn't email {g} at {st.session_state.emails[g]}: {st.session_state.sent[g]}")
            if failed and st.button(f"Retry the {len(failed)} that failed 🔁", width="stretch"):
                send_emails(failed)
                st.rerun()
