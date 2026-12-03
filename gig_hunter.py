import os, re, json
from urllib.parse import urlparse
import requests
import dns.resolver
from pydantic import BaseModel
from google import genai
from google.genai import types

PLACES_KEY = os.environ.get("GOOGLE_PLACES_KEY", "")
SB_URL = os.environ.get("SUPABASE_URL", "")
SB_KEY = os.environ.get("SUPABASE_KEY", "")
SB_HEADERS = {"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}", "Content-Type": "application/json"}
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")

MODEL = "gemini-2.5-flash"  # check AI Studio for current free-tier names
MAX_NEW_PER_RUN = 3         # raise to ~15 after the first clean test run
HEADERS = {"User-Agent": "PhanelloLeadBot/1.0"}

# Adjust to the towns and sectors you actually want to work.
# Keep this short for the first test run.
SEARCHES = [
    "private clinic Aliwal North",
    "guesthouse Aliwal North",
    # "accounting firm Aliwal North",
    # "law firm Aliwal North",
    # "construction contractor Aliwal North",
    # "logistics company Gqeberha",
    # "law firm East London",
    # "construction contractor Tembisa Gauteng",
]

SYSTEM = """You write short cold emails for Phanello Solutions (Pty) Ltd, an IT services company
in South Africa offering: business websites and domains, Microsoft 365 email and licensing,
IT support, and custom software.

Rules:
- Use ONLY facts present in the AUDIT. Do not invent problems, results, clients, or testimonials.
- Never claim Phanello has worked with this company or any other client. It has no clients yet.
- If the audit shows no website, you may offer a website, but do not criticise them for not having one.
- Email body: at most 4 short sentences, then the sign-off. Plain English. No exclamation marks. No marketing language.
- Sign off exactly as:
  Xolisa Yalezo
  Director, Phanello Solutions (Pty) Ltd
  phanellotreasures@gmail.com
- End the body with: "If you would prefer not to hear from us, reply STOP and we will not contact you again."
- relevance: "high" if a clear service gap is visible in the audit, "medium" if only a minor one, "low" if none.
- needs: choose from website, domain, microsoft_365, google_workspace_review, it_support, software, other.
"""


class Pitch(BaseModel):
    needs: list[str]
    relevance: str
    observations: list[str]
    email_subject: str
    email_body: str


def places_search(query: str) -> list[dict]:
    r = requests.post(
        "https://places.googleapis.com/v1/places:searchText",
        headers={
            "X-Goog-Api-Key": PLACES_KEY,
            "X-Goog-FieldMask": "places.id,places.displayName,places.formattedAddress,"
                                "places.websiteUri,places.nationalPhoneNumber",
        },
        json={"textQuery": query, "maxResultCount": 10, "regionCode": "ZA"},
        timeout=30,
    )
    r.raise_for_status()
    return r.json().get("places", [])


def extract_emails(html: str) -> list[str]:
    found = set(re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", html))
    skip = ("example.", "sentry", "wixpress", ".png", ".jpg", ".webp")
    return sorted(e for e in found if not any(s in e.lower() for s in skip))[:5]


def audit_website(url: str | None) -> dict:
    facts = {"has_website": bool(url), "https": None, "status": None,
             "mobile_viewport": None, "emails": [], "ssl_error": False}
    if not url:
        return facts
    try:
        r = requests.get(url, timeout=15, headers=HEADERS, allow_redirects=True)
        facts["status"] = r.status_code
        facts["https"] = r.url.startswith("https://")
        html = r.text[:300000]
        facts["mobile_viewport"] = 'name="viewport"' in html.lower()
        facts["emails"] = extract_emails(html)
    except requests.exceptions.SSLError:
        facts["https"] = False
        facts["ssl_error"] = True
    except Exception as e:
        facts["error"] = type(e).__name__
    return facts


def mail_provider(url: str | None) -> str:
    if not url:
        return "unknown (no website)"
    host = (urlparse(url).hostname or "").removeprefix("www.")
    try:
        answers = dns.resolver.resolve(host, "MX", lifetime=10)
        hosts = " ".join(str(a.exchange).lower() for a in answers)
    except Exception:
        return "no MX records found"
    if "outlook.com" in hosts or "protection.outlook" in hosts:
        return "Microsoft 365"
    if "google" in hosts or "googlemail" in hosts:
        return "Google Workspace"
    return "other or self-hosted"


def already_seen(place_id: str) -> bool:
    r = requests.get(f"{SB_URL}/rest/v1/leads", params={"place_id": f"eq.{place_id}", "select": "id"},
                     headers=SB_HEADERS, timeout=30)
    r.raise_for_status()
    return bool(r.json())


def save_lead(row: dict) -> None:
    r = requests.post(f"{SB_URL}/rest/v1/leads", json=row,
                      headers={**SB_HEADERS, "Prefer": "return=minimal"}, timeout=30)
    r.raise_for_status()


def draft(client, facts: dict) -> Pitch:
    resp = client.models.generate_content(
        model=MODEL,
        contents=f"AUDIT:\n{json.dumps(facts, indent=2)}",
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM,
            response_mime_type="application/json",
            response_schema=Pitch,
        ),
    )
    return Pitch.model_validate_json(resp.text)


def telegram(text: str) -> None:
    requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                  json={"chat_id": TG_CHAT, "text": text[:4000], "disable_web_page_preview": True},
                  timeout=30)


def run() -> None:
    client = genai.Client()
    new_leads = []
    seen_this_run = set()

    for query in SEARCHES:
        if len(new_leads) >= MAX_NEW_PER_RUN:
            break
        for p in places_search(query):
            pid = p["id"]
            if pid in seen_this_run or already_seen(pid):
                continue
            seen_this_run.add(pid)

            url = p.get("websiteUri")
            facts = audit_website(url)
            facts["mail_provider"] = mail_provider(url)
            facts["business_name"] = p.get("displayName", {}).get("text")
            facts["town_or_address"] = p.get("formattedAddress")

            try:
                pitch = draft(client, facts)
            except Exception as e:
                print(f"Draft failed for {pid}: {e}")
                continue

            if pitch.relevance == "low":
                status = "skipped"
            elif not facts["emails"]:
                status = "needs_contact"  # no published email: call or use a contact form by hand
            else:
                status = "pending"

            row = {
                "place_id": pid,
                "name": facts["business_name"],
                "address": facts["town_or_address"],
                "website": url,
                "phone": p.get("nationalPhoneNumber"),
                "emails": facts["emails"],
                "mail_provider": facts["mail_provider"],
                "audit": facts,
                "needs": pitch.needs,
                "relevance": pitch.relevance,
                "observations": pitch.observations,
                "email_subject": pitch.email_subject,
                "email_body": pitch.email_body,
                "status": status,
            }
            save_lead(row)
            new_leads.append(row)

            if len(new_leads) >= MAX_NEW_PER_RUN:
                break

    pending = [l for l in new_leads if l["status"] == "pending"]
    if not new_leads:
        telegram("Gig Hunter: no new leads this run.")
        return

    lines = [f"Gig Hunter: {len(new_leads)} new lead(s), {len(pending)} ready for approval.\n"]
    for l in new_leads:
        lines.append(f"[{l['status']}] {l['name']} | {l['relevance']} | {', '.join(l['needs'])}\n"
                     f"{l['address']}\nEmails: {', '.join(l['emails']) or 'none found'}\n")
    lines.append("Review pending drafts in Supabase, table: leads.")
    telegram("\n".join(lines))


if __name__ == "__main__":
    run()
