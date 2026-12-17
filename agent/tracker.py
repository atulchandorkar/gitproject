"""GCC Bank AI Tracker agent (low-cost edition).

Discovery is free: Google News RSS search feeds (English + Arabic) per bank.
Claude Haiku only screens the new headlines in batches: it keeps bank-specific AI news,
assigns the bank and category, and writes a short English summary.

Usage:
  python agent/tracker.py update                 # daily run (auto-loads history for banks not yet covered)
  python agent/tracker.py backfill [--country QA] [--banks qnb,qib] [--months 24] [--force]
  python agent/tracker.py telegram-test          # send a test message
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Literal

import anthropic
from pydantic import BaseModel, Field

import logos
import annual_reports
import browser
import digest
import dedupe
import newsrooms
import sector
import usecases
import verify

ROOT = Path(__file__).resolve().parent.parent
BANKS_FILE = ROOT / "config" / "banks.json"
NEWS_FILE = ROOT / "data" / "news.json"
REJECTED_FILE = ROOT / "data" / "rejected.json"
STATE_FILE = ROOT / "data" / "state.json"

MODEL = os.environ.get("TRACKER_MODEL") or "claude-haiku-4-5"
BATCH = 40                 # headlines per Claude call
WORKERS = 4                # parallel Claude calls
FEED_PAUSE = 0.8           # seconds between Google News requests (be polite)
SEEN_KEEP_DAYS = 800       # remember screened headlines so they are never paid for twice

# Themes, derived from what the collected news actually covers. Each item has one main
# `category` plus all applicable `topics` (multi-label), so a Copilot rollout with Microsoft
# counts under both "Generative AI & Copilots" and "Tech Vendor Partnerships".
CATEGORY_GUIDE = {
    "AI Strategy & Leadership": "AI strategy, investment plans, AI leadership hires (e.g. Chief AI Officer), AI in results or CEO statements",
    "AI Adoption in Operations": "AI deployed in internal processes: lending, credit, trade finance, KYC/onboarding, HR, back office, automation",
    "Generative AI & Copilots": "generative AI, LLM-based assistants, Copilot rollouts, agentic AI",
    "Tech Vendor Partnerships": "partnerships, MoUs, contracts or programmes with technology vendors, AI firms or consultancies",
    "Customer-Facing AI": "AI assistants/chatbots for customers, personalisation, AI-powered products and offers",
    "Fraud, Risk & Compliance": "AI for fraud, AML, cyber threats, risk, Shariah or regulatory compliance, responsible-AI governance",
    "AI Skills & Talent": "AI training, upskilling, hackathons/promptathons, AI forums, academies, student programmes",
    "Awards & Rankings": "AI or digital awards, indices and rankings",
    "AI Regulation & Policy": "central-bank or regulator AI rules, guidance, sandboxes and supervisory AI tools",
}
CATEGORIES = list(CATEGORY_GUIDE)
Category = Literal[
    "AI Strategy & Leadership", "AI Adoption in Operations", "Generative AI & Copilots", "Tech Vendor Partnerships",
    "Customer-Facing AI", "Fraud, Risk & Compliance", "AI Skills & Talent", "Awards & Rankings",
    "AI Regulation & Policy",
]
CATEGORY_TEXT = "\n".join(f"- {k}: {v}" for k, v in CATEGORY_GUIDE.items())

AI_TERMS_EN = ('AI OR "artificial intelligence" OR "generative AI" OR GenAI OR "machine learning" OR chatbot '
               'OR "virtual assistant" OR "AI-powered" OR agentic OR LLM')
AI_TERMS_AR = '"الذكاء الاصطناعي" OR "ذكاء اصطناعي" OR "التعلم الآلي"'
# Cheap local pre-filter: a headline must mention AI-ish words before Claude ever sees it.
AI_RE = re.compile(
    r"\b(ai|a\.i\.|genai|gen ai|llm|llms|gpt|copilot|chatbot|chat bot|agentic|machine learning|"
    r"artificial intelligence|generative|virtual assistant|digital assistant|ai-powered|ai-driven|"
    r"automation|robotic|robo|algorithm|predictive|analytics|data platform|digital human|avatar|"
    r"intelligent|smart assistant|voice assistant|biometric|facial recognition)\b"
    r"|الذكاء الاصطناعي|ذكاء اصطناعي|الذكاء الإصطناعي|التعلم الآلي|روبوت|مساعد افتراضي|المساعد الرقمي|التحليلات",
    re.IGNORECASE,
)
# Short codes that are distinctive enough to search on their own.
SHORT_OK = {"QNB", "QIB", "FAB", "SNB", "NBK", "KFH", "DIB", "ADIB", "ADCB", "ENBD", "QIIB", "BisB", "SAMA",
            "CBUAE", "SAIB", "NBB", "KIB", "BBK", "RAKBANK"}


class FatalAPIError(RuntimeError):
    """Billing/auth problems: retrying other batches is pointless."""


# --------------------------------------------------------------------------- #
# Models for Claude's structured output
# --------------------------------------------------------------------------- #
class Kept(BaseModel):
    i: int = Field(description="index of the headline in the input list")
    bank_id: str = Field(description="id of the bank the news is about, from the bank list")
    title: str = Field(description="clear English headline (translate Arabic), max ~110 chars")
    summary: str = Field(description="one or two English sentences, ONLY facts stated or directly implied by the headline")
    category: Category = Field(description="the single main theme")
    topics: list[Category] = Field(description="every theme that applies (1-3), including the main one")
    tags: list[str] = Field(description="1-4 short AI topic tags, e.g. 'GenAI', 'Chatbot', 'Fraud detection'")
    partners: list[str] = Field(description="technology partners named in the headline, else empty")
    impact: str = Field(description="number/outcome stated in the headline (e.g. '$100m investment'), else empty")


class Screened(BaseModel):
    items: list[Kept]


class Retag(BaseModel):
    i: int
    category: Category
    topics: list[Category]


class Retagged(BaseModel):
    items: list[Retag]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def load_json(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(path)


def today() -> dt.date:
    """Today in Qatar time (UTC+3): runs start before 03:00 Qatar time, when the UTC date is still yesterday."""
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=3)).date()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def title_tokens(title: str) -> set[str]:
    stop = {"the", "a", "an", "and", "of", "to", "in", "for", "with", "on", "its", "by", "at", "as", "new",
            "bank", "launches", "announces"}
    return {w for w in re.findall(r"[\w]+", title.lower()) if w not in stop and len(w) > 2}


def similar(a: str, b: str, threshold: float = 0.5) -> bool:
    ta, tb = title_tokens(a), title_tokens(b)
    return bool(ta and tb) and len(ta & tb) / len(ta | tb) >= threshold


def key_of(title: str) -> str:
    return hashlib.sha1(" ".join(sorted(title_tokens(title))).encode()).hexdigest()[:14]


def is_arabic(s: str) -> bool:
    return bool(re.search(r"[؀-ۿ]", s))


# --------------------------------------------------------------------------- #
# Free discovery: Google News RSS
# --------------------------------------------------------------------------- #
def search_terms(b: dict) -> list[str]:
    terms = [b["name"]] + list(b.get("aliases", [])) + [b["short"]]
    out = []
    for t in terms:
        t = t.strip()
        if t and t not in out and (" " in t or len(t) >= 5 or t in SHORT_OK):
            out.append(t)
    return out


def gnews(query: str, lang: str) -> list[dict]:
    params = {"q": query, "hl": lang, "gl": "AE", "ceid": f"AE:{lang}"}
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (GCC-Bank-AI-Tracker)"})
    for attempt in range(3):
        try:
            body = urllib.request.urlopen(req, timeout=25).read()
            break
        except Exception as exc:
            if attempt == 2:
                print(f"  ! feed failed ({exc!r}): {query[:60]}", file=sys.stderr)
                return []
            time.sleep(3 * (attempt + 1))
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return []
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        src_el = it.find("source")
        source = (src_el.text or "").strip() if src_el is not None else ""
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3].strip()
        try:
            date = email.utils.parsedate_to_datetime(it.findtext("pubDate") or "").date()
        except (TypeError, ValueError):
            continue
        link = (it.findtext("link") or "").strip()
        if title and link:
            out.append({"title": title, "url": link, "source": source, "date": date.isoformat(),
                        "language": "ar" if is_arabic(title) else "en"})
    return out


def bank_queries(b: dict, window: tuple[dt.date, dt.date] | None) -> list[tuple[str, str]]:
    names = " OR ".join(f'"{t}"' for t in search_terms(b))
    when = f" after:{window[0].isoformat()} before:{window[1].isoformat()}" if window else " when:7d"
    qs = [(f"({names}) ({AI_TERMS_EN}){when}", "en")]
    if b.get("name_ar"):
        qs.append((f'"{b["name_ar"]}" ({AI_TERMS_AR}){when}', "ar"))
    return qs


# AI said in the article itself (stricter than the headline pre-filter: no "analytics", "automation" …)
AI_BODY_RE = re.compile(r"\b(artificial intelligence|generative ai|gen ?ai|machine learning|large language models?|"
                        r"agentic|ai[- ](?:driven|powered|enabled|based|led)|ai)\b|الذكاء الاصطناعي|ذكاء اصطناعي", re.I)
MAX_BODY_CHECKS = 60       # articles opened per daily run for headlines that don't mention AI


def article_ai_sentences(text: str, bank: dict) -> str:
    """The article's sentences that mention AI, if the article names the bank; '' otherwise."""
    low = text.lower()
    if not any(n and n.lower() in low for n in [bank["name"], bank["short"], *bank.get("aliases", []), bank.get("name_ar", "")]):
        return ""
    sents = re.split(r"(?<=[.!?؟])\s+", re.sub(r"\s+", " ", text))
    hits = [x for x in sents if AI_BODY_RE.search(x) and 40 <= len(x) <= 450]
    return " … ".join(hits[:3])[:600]


def body_check(cands: list[dict], banks: dict, state: dict) -> list[dict]:
    """Headlines found by a bank's AI news search that don't say "AI": open the article (Google News links in the
    real browser, which follows Google's redirect to the publisher) and keep the story if its text says AI.
    E.g. "QIB enhances digital banking with personalized mobile app features" – AI-driven personalised offers."""
    seen = state.setdefault("body_checked", {})
    cutoff = (today() - dt.timedelta(days=60)).isoformat()
    for k in [k for k, d in seen.items() if d < cutoff]:
        del seen[k]
    picked, kept = [], []
    trusted = lambda c: bool(verify._TRUSTED_RE.search(c.get("source") or ""))
    # featured bank first, then trusted outlets (Zawya, QNA, WAM, Gulf papers …), newest first
    order = sorted(cands, key=lambda c: c["date"], reverse=True)
    order.sort(key=lambda c: (not banks[c["bank_hint"]].get("featured"), not trusted(c)))
    for c in order:
        key = hashlib.sha1(f"{c['bank_hint']}|{c['title']}".encode()).hexdigest()[:16]
        if key in seen or any(c["bank_hint"] == p["bank_hint"] and similar(c["title"], p["title"]) for p in picked):
            continue
        if len(picked) >= MAX_BODY_CHECKS:
            break                        # the rest are checked on the next run
        picked.append(c)
        seen[key] = today().isoformat()
        text, final = None, c["url"]
        try:
            if "news.google.com" in c["url"]:
                final, text, _ = browser.page_text(c["url"], "news")
                if "news.google.com" in final:
                    text = None          # Google did not pass the browser on to the article
            else:
                text = verify.page_text(c["url"])
        except Exception:
            text = None
        ai = article_ai_sentences(text or "", banks[c["bank_hint"]])
        if ai:
            c["ai_snippet"] = ai
            c["url"] = final
            kept.append(c)
    if picked:
        print(f"  articles opened for headlines without AI words: {len(picked)}, "
              f"{len(kept)} talk about AI")
    return kept


def discover(banks: list[dict], windows: list[tuple[dt.date, dt.date] | None],
             extra: list[dict] | None = None, state: dict | None = None) -> list[dict]:
    """Fetch headlines for each bank/window, pre-filter for AI words, collapse duplicate stories.

    `extra` are already-filtered candidates from other sources (bank newsrooms); they win as the
    primary link when the same story also appears in the news. With `state` (the daily run), headlines from a
    bank's AI search that don't mention AI are checked against the article text (see body_check).
    """
    found: list[dict] = list(extra or [])
    maybe: list[dict] = []
    for b in banks:
        for w in windows:
            for q, lang in bank_queries(b, w):
                for c in gnews(q, lang):
                    c["bank_hint"] = b["id"]
                    if AI_RE.search(c["title"]):
                        found.append(c)
                    elif state is not None and c["date"] >= (today() - dt.timedelta(days=14)).isoformat():
                        maybe.append(c)
                time.sleep(FEED_PAUSE)
            if state is not None and w is None:
                # all of the bank's news of the last 3 days: Google matches the AI words of the query above only in
                # headlines and snippets, so an AI story with a plain headline never comes back from it
                names = " OR ".join(f'"{t}"' for t in search_terms(b))
                for c in gnews(f"({names}) when:3d", "en"):
                    if not AI_RE.search(c["title"]):
                        c["bank_hint"] = b["id"]
                        maybe.append(c)
                time.sleep(FEED_PAUSE)
    if maybe:
        maybe = [c for c in maybe if not any(c["bank_hint"] == f["bank_hint"] and similar(c["title"], f["title"])
                                             for f in found)]
        found += body_check(maybe, {b["id"]: b for b in banks}, state)
    # Drop exact repeats, then collapse the same story from several outlets (same bank, similar title, ≤7 days).
    found = list({(c["bank_hint"], c["url"]): c for c in found}.values())
    found.sort(key=lambda c: (c["date"], not c["source"].endswith("newsroom")))
    clusters: list[dict] = []
    for c in found:
        for k in clusters:
            if (k["bank_hint"] == c["bank_hint"] and similar(k["title"], c["title"])
                    and abs((dt.date.fromisoformat(k["date"]) - dt.date.fromisoformat(c["date"])).days) <= 7):
                if c["url"] != k["url"] and all(c["url"] != o["url"] for o in k["other_sources"]) \
                        and len(k["other_sources"]) < 5:
                    k["other_sources"].append({"url": c["url"], "name": c["source"]})
                break
        else:
            c["other_sources"] = []
            clusters.append(c)
    return clusters


# --------------------------------------------------------------------------- #
# Claude screening (the only paid step)
# --------------------------------------------------------------------------- #
def system_prompt(banks: dict) -> str:
    lines = "\n".join(f"{b['id']} | {b['name']} | {b.get('name_ar', '')} | {b['country']} | {b['type']}"
                      for b in banks.values())
    return f"""You screen news headlines for the Head of AI at a GCC bank. Keep ONLY headlines about a specific \
bank from the list below doing something with AI itself: AI strategy or investment, AI/GenAI/ML deployments, \
AI-powered products or assistants, AI for fraud/AML/risk/compliance, AI-driven automation, data & AI platforms, \
AI partnerships where the bank is a party, AI talent programmes, AI awards or measurable AI outcomes, executives \
describing the bank's own AI plans, and central-bank AI regulation or supervisory AI tools.

REJECT: general AI/tech news; fintech or startup news where no listed bank is a party; market, economy or stock \
commentary (e.g. a bank's research report about AI in the economy); generic digital news with no AI element; \
headlines where the bank is unclear; anything you are not confident about. Most headlines should be rejected.

The bank_hint tells you which bank's search found the headline, but assign the bank the headline is actually about \
(use its id) or reject it. Some headlines don't mention AI but come with article_ai_text: the sentences of the \
article itself that mention AI. Judge those by that text (e.g. a mobile-app update that adds AI-driven personalised \
offers qualifies; a passing mention of AI in a general statement does not). Write everything in English. The summary \
must not invent details that are not in the headline or article_ai_text. Themes (pick one main category and all topics that apply):
{CATEGORY_TEXT}

Return only the kept headlines; return an empty list if none qualify.

Banks (id | name | Arabic name | country | type):
{lines}"""


class Screener:
    def __init__(self, banks: dict) -> None:
        self.client = anthropic.Anthropic(max_retries=4)
        self.system = system_prompt(banks)
        self.banks = banks

    def screen(self, batch: list[dict]) -> list[Kept]:
        rows = "\n".join(json.dumps({"i": i, "bank_hint": c["bank_hint"], "date": c["date"], "source": c["source"],
                                     "title": c["title"], **({"article_ai_text": c["ai_snippet"]} if c.get("ai_snippet") else {})},
                                    ensure_ascii=False) for i, c in enumerate(batch))
        try:
            resp = self.client.messages.parse(
                model=MODEL,
                max_tokens=8000,
                system=[{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": f"Headlines:\n{rows}"}],
                output_format=Screened,
            )
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise FatalAPIError(str(exc)) from exc
        except anthropic.BadRequestError as exc:
            if "credit balance" in str(exc).lower():
                raise FatalAPIError("Anthropic credit balance is too low") from exc
            raise
        if resp.stop_reason == "refusal" or resp.parsed_output is None:
            return []
        return [k for k in resp.parsed_output.items if 0 <= k.i < len(batch) and k.bank_id in self.banks]

    def screen_all(self, cands: list[dict]) -> list[tuple[dict, Kept]]:
        batches = [cands[i:i + BATCH] for i in range(0, len(cands), BATCH)]
        kept: list[tuple[dict, Kept]] = []
        with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(self.screen, b): b for b in batches}
            for fut in cf.as_completed(futures):
                batch = futures[fut]
                try:
                    kept += [(batch[k.i], k) for k in fut.result()]
                except FatalAPIError:
                    for f in futures:
                        f.cancel()
                    raise
                except Exception as exc:
                    print(f"  ! screening batch failed: {exc!r}", file=sys.stderr)
                    for c in batch:          # let these be retried next run
                        c["_failed"] = True
        return kept


# --------------------------------------------------------------------------- #
# Tracker
# --------------------------------------------------------------------------- #
class Tracker:
    def __init__(self) -> None:
        cfg = load_json(BANKS_FILE, {})
        self.countries = {c["code"]: c for c in cfg["countries"]}
        self.banks = {b["id"]: b for b in cfg["banks"]}
        self.news = load_json(NEWS_FILE, {"updated_at": None, "items": []})
        self.state = load_json(STATE_FILE, {})
        self.state.setdefault("seen", {})
        self.state.setdefault("history_loaded", {})
        self.state.pop("backfilled", None)  # from the old web-search edition
        self.state.setdefault("pending", [])   # waiting for a second outlet to confirm them
        self.state.setdefault("retry", [])     # verification could not run; try again next time
        self.rejected = load_json(REJECTED_FILE, [])
        self.checker = verify.FactChecker(MODEL, lambda exc: FatalAPIError(f"Anthropic API: {exc}"))

    def save(self) -> None:
        cutoff = (today() - dt.timedelta(days=SEEN_KEEP_DAYS)).isoformat()
        self.state["seen"] = {k: v for k, v in self.state["seen"].items() if v >= cutoff}
        self.news["items"].sort(key=lambda i: (i["date"], i["added_at"]), reverse=True)
        self.news["updated_at"] = now_iso()
        save_json(NEWS_FILE, self.news)
        save_json(STATE_FILE, self.state)
        save_json(REJECTED_FILE, self.rejected[-3000:])

    def process(self, cands: list[dict], screener: Screener, min_date: dt.date) -> list[dict]:
        seen = self.state["seen"]
        promoted = self.corroborate_pending(cands)
        fresh = [c for c in cands if key_of(c["title"]) not in seen and c["date"] >= min_date.isoformat()]
        print(f"  {len(cands)} headlines found, {len(fresh)} new to screen")
        kept = screener.screen_all(fresh) if fresh else []
        for c in fresh:
            if not c.get("_failed"):
                seen[key_of(c["title"])] = c["date"]
        drafts = [d for d in (self.draft(c, k) for c, k in kept) if not self.merge_into_existing(d)]
        return promoted + self.check_and_add(drafts)

    def draft(self, c: dict, k: Kept) -> dict:
        bank = self.banks[k.bank_id]
        return {
            "id": hashlib.sha1(f"{k.bank_id}|{c['url']}".encode()).hexdigest()[:12],
            "bank_id": k.bank_id, "country": bank["country"], "date": c["date"],
            "title": k.title.strip(), "summary": k.summary.strip(), "category": k.category,
            "topics": list(dict.fromkeys([k.category, *k.topics]))[:3],
            "tags": [t.strip() for t in k.tags if t.strip()][:5],
            "partners": [p.strip() for p in k.partners if p.strip()], "impact": k.impact.strip(),
            "source_url": c["url"], "source_name": c["source"], "source_title": c["title"],
            "sources": [{"url": c["url"], "name": c["source"]}] + list(c.get("other_sources", [])),
            "language": c["language"], "added_at": now_iso(),
        }

    def bank_names(self, bank_id: str) -> list[str]:
        b = self.banks[bank_id]
        extra = ["central bank"] if b["type"] == "central" else []
        return [b["name"], b["short"], *b.get("aliases", []), *verify.arabic_names(b), *extra]

    def _same_story(self, a: dict, b: dict) -> bool:
        return (a["bank_id"] == b["bank_id"] and a.get("source_type") == b.get("source_type")
                and abs((dt.date.fromisoformat(a["date"]) - dt.date.fromisoformat(b["date"])).days) <= 10
                and (a["source_url"] == b["source_url"]
                     or dedupe.lexical_same([a["title"], a.get("source_title") or a["title"]],
                                            [b["title"], b.get("source_title") or b["title"]], self.bank_names(a["bank_id"]))))

    def dedupe_news(self) -> None:
        """Merge copies of the same story (word match, then a cheap AI check on close pairs)."""
        before = len(self.news["items"])
        names = lambda i: self.bank_names(i["bank_id"])
        news = [i for i in self.news["items"] if i.get("source_type") != "annual_report"]
        reports = [i for i in self.news["items"] if i.get("source_type") == "annual_report"]
        news = dedupe.dedupe(news, lambda i: i["bank_id"], names, self.checker.ask,
                             self.state.setdefault("dup_verdicts", {}), near_days=7)
        # Annual-report items are different disclosures from one report (repeats are already combined when the
        # report is read), so they are never merged on the AI's judgement – only exact word-for-word repeats.
        reports = dedupe.dedupe(reports, lambda i: f'{i["bank_id"]}|{i["report"]["year"]}', names, None, {},
                                fuzzy=False)
        self.news["items"] = news + reports
        if len(self.news["items"]) < before:
            print(f"  merged {before - len(self.news['items'])} duplicate stories")

    def merge_into_existing(self, d: dict) -> bool:
        """A story already on the dashboard: just record the extra outlets."""
        dup = next((i for i in self.news["items"] if self._same_story(i, d)), None)
        if not dup:
            return False
        have = {s["url"] for s in dup["sources"]}
        dup["sources"] += [s for s in d["sources"] if s["url"] not in have][: max(0, 8 - len(dup["sources"]))]
        return True

    def check_and_add(self, drafts: list[dict]) -> list[dict]:
        retry = [r for r in self.state["retry"] if r.get("tries", 0) < 3]
        self.state["retry"] = []
        drafts = drafts + retry
        if not drafts:
            return []
        publish, pending, rejected = verify.verify(drafts, self.banks, self.checker, today())
        for it in rejected:
            reason = it.pop("rejected_reason")
            if "(retry)" in reason or "could not be read" in reason:
                it["tries"] = it.get("tries", 0) + 1
                if it["tries"] < 3:
                    self.state["retry"].append(it)
                    continue
            self.rejected.append({"checked": today().isoformat(), "bank_id": it["bank_id"], "date": it["date"],
                                  "title": it.get("source_title") or it["title"], "source_url": it["source_url"],
                                  "source": it["source_name"], "reason": reason})
        self.state["pending"] += [p for p in pending if not any(self._same_story(p, q) for q in self.state["pending"])]
        added = []
        for it in publish:
            it.pop("tries", None)
            if not self.merge_into_existing(it):
                self.news["items"].append(it)
                added.append(it)
        print(f"  verified: {len(added)} published, {len(pending)} awaiting a second source, "
              f"{len(rejected)} rejected/retrying")
        return added

    def corroborate_pending(self, cands: list[dict]) -> list[dict]:
        """Publish held-back items once an independent outlet reports the same story; expire old ones."""
        keep, promoted = [], []
        cutoff = (today() - dt.timedelta(days=verify.PENDING_DAYS)).isoformat()
        for p in self.state["pending"]:
            level = verify.trust_level(p, self.banks[p["bank_id"]])   # the trusted list may have grown
            if level:
                p["verification"]["level"] = level
            names = {s["name"].lower() for s in p["sources"]}
            for c in cands:
                if (c["bank_hint"] == p["bank_id"] and c["source"].lower() not in names
                        and similar(c["title"], p.get("source_title") or p["title"], 0.45)
                        and abs((dt.date.fromisoformat(c["date"]) - dt.date.fromisoformat(p["date"])).days) <= 10):
                    p["sources"].append({"url": c["url"], "name": c["source"]})
                    p["verification"]["level"] = verify.trust_level(p, self.banks[p["bank_id"]]) or "corroborated"
                    break
            if p["verification"]["level"] != "pending":
                if len((p.get("summary") or "").strip()) < 40:
                    p["summary"] = ""   # filled by fill_missing_summaries
                if not self.merge_into_existing(p):
                    self.news["items"].append(p)
                    promoted.append(p)
            elif p["added_at"][:10] < cutoff:
                self.rejected.append({"checked": today().isoformat(), "bank_id": p["bank_id"], "date": p["date"],
                                      "title": p.get("source_title") or p["title"], "source_url": p["source_url"],
                                      "source": p["source_name"],
                                      "reason": f"no second outlet confirmed it within {verify.PENDING_DAYS} days"})
            else:
                keep.append(p)
        self.state["pending"] = keep
        return promoted

    def retag_missing(self) -> None:
        """Give items saved under the old category scheme the current themes (one cheap call per 30 items)."""
        todo = [i for i in self.news["items"] if not i.get("topics") or i.get("category") not in CATEGORY_GUIDE]
        if not todo:
            return
        print(f"Re-tagging {len(todo)} items with the current themes …")
        client = anthropic.Anthropic(max_retries=4)
        for n in range(0, len(todo), 30):
            batch = todo[n:n + 30]
            rows = "\n".join(json.dumps({"i": j, "bank": self.banks[it["bank_id"]]["name"], "title": it["title"],
                                         "summary": it.get("summary", ""), "partners": it.get("partners", [])},
                                        ensure_ascii=False) for j, it in enumerate(batch))
            try:
                resp = client.messages.parse(
                    model=MODEL, max_tokens=6000, output_format=Retagged,
                    system=f"Assign themes to bank AI news items. Themes:\n{CATEGORY_TEXT}\n"
                           "Give one main category and all topics that apply (1-3, including the main one). "
                           "Any item naming a technology vendor or consultancy as partner includes "
                           "'Tech Vendor Partnerships'.",
                    messages=[{"role": "user", "content": rows}],
                )
            except anthropic.BadRequestError as exc:
                if "credit balance" in str(exc).lower():
                    raise FatalAPIError("Anthropic credit balance is too low") from exc
                raise
            for t in (resp.parsed_output.items if resp.parsed_output else []):
                if 0 <= t.i < len(batch):
                    batch[t.i]["category"] = t.category
                    batch[t.i]["topics"] = list(dict.fromkeys([t.category, *t.topics]))[:3]
        self.save()

    def recheck_name_rejections(self) -> None:
        """One-time: items rejected only because an Arabic headline used the bank's short Arabic name are
        rediscovered (their banks' history is reloaded) and checked again with the improved name matching."""
        done = self.state.setdefault("migrations", [])
        if "arabic-names-v1" in done:
            return
        hit = [r for r in self.rejected if "is not named in the source" in r["reason"]]
        for r in hit:
            self.state["seen"].pop(key_of(r["title"]), None)
            self.state["history_loaded"].pop(r["bank_id"], None)
        self.rejected = [r for r in self.rejected if r not in hit]
        done.append("arabic-names-v1")
        if hit:
            print(f"Re-checking {len(hit)} items rejected over Arabic bank names ({len({r['bank_id'] for r in hit})} banks)")
        self.save()

    def reload_unverifiable_history(self) -> None:
        """Headlines saved before the original headline was recorded cannot be fact-checked (their Google News
        links can't be opened). Drop them and reload history, so they come back through the full checks."""
        stale = lambda i: "news.google.com" in i["source_url"] and not i.get("source_title")
        n = sum(map(stale, self.news["items"])) + sum(map(stale, self.state["retry"])) + sum(map(stale, self.state["pending"]))
        if not n:
            return
        print(f"Reloading history: {n} earlier headlines had no original headline to verify against")
        self.news["items"] = [i for i in self.news["items"] if not stale(i)]
        self.state["retry"] = [i for i in self.state["retry"] if not stale(i)]
        self.state["pending"] = [i for i in self.state["pending"] if not stale(i)]
        self.state["history_loaded"] = {}
        self.state["seen"] = {}
        self.save()

    def fill_missing_summaries(self) -> None:
        """Published items without a proper two-line summary get one (from the article or original headline)."""
        todo = [i for i in self.news["items"] if len((i.get("summary") or "").strip()) < 40]
        if not todo:
            return
        print(f"Writing summaries for {len(todo)} items …")
        staged = []
        for it in todo:
            got = verify.evidence_for(it, self.banks[it["bank_id"]])
            if got:
                staged.append((it, got[0], got[1]))
            else:
                it["summary"] = verify.fallback_summary(it, self.banks[it["bank_id"]])
        verify.fill_summaries(staged, self.banks, self.checker)
        self.save()

    def reverify_legacy(self) -> None:
        """Items saved before verification existed are re-checked once, like new ones."""
        legacy = [i for i in self.news["items"] if "verification" not in i]
        if not legacy:
            return
        print(f"Re-checking {len(legacy)} earlier items …")
        self.news["items"] = [i for i in self.news["items"] if "verification" in i]
        for i in legacy:
            extra = [{"url": u if isinstance(u, str) else u["url"], "name": "" if isinstance(u, str) else u["name"]}
                     for u in i.pop("other_sources", [])]
            i["sources"] = [{"url": i["source_url"], "name": i["source_name"]}] + extra
        try:
            self.check_and_add(legacy)
        except BaseException:
            # put them back untouched so an interrupted run (e.g. no API credit) never loses items
            ids = {i["id"] for i in self.news["items"]}
            self.news["items"] += [i for i in legacy if i["id"] not in ids]
            self.state["retry"] = [r for r in self.state["retry"] if r["id"] not in {i["id"] for i in legacy}]
            raise
        self.save()

    def history(self, bank_ids: list[str], months: int, screener: Screener) -> list[dict]:
        end = today()
        start = end - dt.timedelta(days=int(months * 30.5))
        windows, s = [], start
        while s < end:  # quarterly windows: Google News returns at most ~100 results per query
            e = min(s + dt.timedelta(days=92), end + dt.timedelta(days=1))
            windows.append((s, e))
            s = e
        self.reverify_legacy()
        self.retag_missing()
        self.fill_missing_summaries()
        added_all: list[dict] = []
        print(f"Loading history for {len(bank_ids)} banks since {start} ({len(windows)} windows each) …")
        for bid in bank_ids:
            b = self.banks[bid]
            added = self.process(discover([b], windows), screener, start)
            self.state["history_loaded"][bid] = today().isoformat()
            added_all += added
            print(f"  {b['short']}: +{len(added)}")
            self.save()  # checkpoint after every bank
        return added_all

    def update(self, screener: Screener) -> list[dict]:
        self.reverify_legacy()
        self.retag_missing()
        self.fill_missing_summaries()
        print("Daily update (bank newsrooms + last 7 days of news) …")
        banks = list(self.banks.values())
        from_newsrooms = newsrooms.scan_all(banks, self.state, AI_RE, today())
        added = self.process(discover(banks, [None], from_newsrooms, self.state), screener, today() - dt.timedelta(days=60))
        self.dedupe_news()
        live = {id(i) for i in self.news["items"]}
        added = [a for a in added if id(a) in live]   # a merged copy is not news
        self.fill_missing_summaries()   # items published in this run (incl. newly confirmed ones)
        self.state["last_update"] = now_iso()
        self.save()
        return added


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def verification_label(i: dict) -> str:
    v = i.get("verification") or {}
    outlets = len({s["name"].lower() for s in i.get("sources", []) if s.get("name")})
    label = {"official": "Official bank release", "trusted": "Trusted outlet",
             "corroborated": f"Confirmed by {outlets} outlets"}.get(v.get("level"), "")
    if label and v.get("evidence") == "article":
        label += " · checked against full article"
    return label


class Telegram:
    def __init__(self, banks: dict, countries: dict) -> None:
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_ids = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
        self.dashboard = os.environ.get("DASHBOARD_URL", "").strip().rstrip("/")
        self.banks, self.countries = banks, countries

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_ids)

    def send(self, text: str) -> None:
        if not self.enabled:
            return
        for chat in self.chat_ids:
            body = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                           "disable_web_page_preview": "true"}).encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{self.token}/sendMessage", data=body)
            try:
                urllib.request.urlopen(req, timeout=30).read()
            except Exception as exc:
                print(f"  ! telegram send failed for {chat}: {exc!r}", file=sys.stderr)
            time.sleep(1.1)  # stay under Telegram's per-chat rate limit

    def format_item(self, i: dict) -> str:
        b, c = self.banks[i["bank_id"]], self.countries[i["country"]]
        esc = html.escape
        lines = [f"{c['flag']} <b>{esc(b['short'])}</b> · {esc(i['category'])}", f"<b>{esc(i['title'])}</b>",
                 esc(i["summary"])]
        if i.get("impact"):
            lines.append(f"📈 {esc(i['impact'])}")
        link = f'<a href="{esc(i["source_url"], quote=True)}">{esc(i["source_name"] or "Source")}</a>'
        if self.dashboard:
            link += f' · <a href="{self.dashboard}/#/bank/{i["bank_id"]}">Bank history</a>'
        lines.append(f"🗓 {i['date']} · {link}")
        badge = verification_label(i)
        if badge:
            lines.append(f"✅ {esc(badge)}")
        return "\n".join(lines)

    def notify(self, items: list[dict]) -> None:
        if not self.enabled or not items:
            return
        recent = sorted(items, key=lambda i: i["date"], reverse=True)
        if len(recent) <= 12:
            for i in recent:
                self.send("🤖 <b>GCC Banking – AI Pulse Monitor</b>\n\n" + self.format_item(i))
            return
        chunks, cur = [], f"🤖 <b>AI Pulse Monitor · {len(recent)} new GCC bank AI updates</b>\n"
        for i in recent:
            b, c = self.banks[i["bank_id"]], self.countries[i["country"]]
            line = (f"\n{c['flag']} <b>{html.escape(b['short'])}</b> – "
                    f'<a href="{html.escape(i["source_url"], quote=True)}">{html.escape(i["title"])}</a> ({i["date"]})')
            if len(cur) + len(line) > 3900:
                chunks.append(cur)
                cur = ""
            cur += line
        if self.dashboard:
            cur += f'\n\n<a href="{self.dashboard}">Open dashboard</a>'
        chunks.append(cur)
        for chunk in chunks:
            self.send(chunk)


    def notify_reports(self, items: list[dict]) -> None:
        """One message per bank report: how many AI disclosures it contained, with the top ones."""
        if not self.enabled or not items:
            return
        by_report: dict[tuple, list[dict]] = {}
        for i in items:
            by_report.setdefault((i["bank_id"], i["report"]["year"]), []).append(i)
        esc = html.escape
        msg = f"📘 <b>AI in bank annual reports</b> · {len(items)} disclosures from {len(by_report)} reports"
        for (bid, year), its in sorted(by_report.items(), key=lambda kv: -len(kv[1]))[:15]:
            b, c = self.banks[bid], self.countries[self.banks[bid]["country"]]
            link = f' · <a href="{self.dashboard}/#/bank/{bid}">view</a>' if self.dashboard else ""
            block = "\n".join([f"\n{c['flag']} <b>{esc(b['short'])}</b> Annual Report {year}: {len(its)}{link}"]
                               + [f"• {esc(i['title'][:160])}" for i in its[:3]])
            if len(msg) + len(block) > 3900:     # whole blocks only, so no HTML tag is ever cut (Telegram limit 4096)
                break
            msg += "\n" + block
        self.send(msg)

    def notify_sector(self, items: list[dict], first_load: bool, countries: dict) -> None:
        if not self.enabled or not items:
            return
        if first_load or len(items) > 8:
            link = f'\n<a href="{self.dashboard}/#/sector">Open GCC Banking Sector Insights</a>' if self.dashboard else ""
            self.send(f"📊 <b>GCC Banking Sector Insights</b>\n<b>{len(items)}</b> studies, rankings, regulations and "
                      f"market data on AI in GCC banking added.{link}")
            return
        for it in sorted(items, key=lambda i: i["date"], reverse=True):
            self.send(sector.format_telegram(it, self.dashboard, countries))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
DIGESTS = ROOT / "data" / "digests.json"


def weekly_digest(tracker: "Tracker", tg: "Telegram", end: dt.date) -> None:
    try:
        sec_items = load_json(ROOT / "data" / "sector.json", {"items": []}).get("items", [])
        d = digest.build(tracker.news["items"], sec_items, tracker.banks, tracker.checker.ask, end, now_iso())
        digest.save(DIGESTS, d)
        tg.send(digest.telegram(d, {i["id"]: i for i in tracker.news["items"]}, {i["id"]: i for i in sec_items},
                                tracker.banks, tracker.countries, tg.dashboard))
        print(f"Weekly digest {d['start']} – {d['end']}: {d['counts']['news']} stories, "
              f"{len(d['takeaways'])} takeaways, sent to Telegram.")
    except FatalAPIError:
        raise
    except Exception as exc:   # never lose the run over the digest
        print(f"  ! weekly digest failed: {exc!r}", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["update", "backfill", "telegram-test", "digest"])
    ap.add_argument("--country", help="Backfill only this country code (e.g. QA)")
    ap.add_argument("--banks", help="Comma-separated bank ids to backfill")
    ap.add_argument("--months", type=int, default=24)
    ap.add_argument("--force", action="store_true", help="Reload history even for banks already loaded")
    args = ap.parse_args()

    tracker = Tracker()
    tg = Telegram(tracker.banks, tracker.countries)

    # Several daily schedules (from 02:13 Qatar time, because GitHub often starts scheduled runs late or
    # skips them): a scheduled run does nothing if an update already ran today (Qatar time), so the backups
    # skip after the day's first run, while a manual run the evening before never stops the next morning's run.
    if args.mode == "update" and os.environ.get("SCHEDULED_RUN") == "true" and tracker.state.get("last_update"):
        qatar = dt.timezone(dt.timedelta(hours=3))
        last = dt.datetime.fromisoformat(tracker.state["last_update"]).astimezone(qatar).date()
        if last == dt.datetime.now(qatar).date():
            print(f"Already updated at {tracker.state['last_update']} – nothing to do for this scheduled run.")
            return

    if args.mode == "telegram-test":
        if not tg.enabled:
            sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
        tg.send("✅ GCC Banking – AI Pulse Monitor is connected. You'll receive new bank AI updates here.")
        return

    if args.mode == "digest":   # send the weekly digest now (for the 7 days ending yesterday)
        weekly_digest(tracker, tg, digest.qatar_today() - dt.timedelta(days=1))
        return

    try:  # free: refresh bank logos for the dashboard (every 60 days per bank)
        logos.refresh(list(tracker.banks.values()), ROOT / "data", today())
        logos.refresh_publishers(sector.PUBLISHERS, ROOT / "data", today())
    except Exception as exc:
        print(f"  ! logo refresh failed: {exc!r}", file=sys.stderr)

    screener = Screener(tracker.banks)
    try:
        if args.mode == "backfill":
            ids = [b.strip() for b in args.banks.split(",")] if args.banks else [
                b["id"] for b in tracker.banks.values() if not args.country or b["country"] == args.country.upper()]
            ids = [i for i in ids if i in tracker.banks and (args.force or i not in tracker.state["history_loaded"])]
            added = tracker.history(ids, args.months, screener)
            if added:
                tg.send(f"📚 History loaded: <b>{len(added)}</b> AI initiatives added for {len(ids)} banks."
                        + (f'\n<a href="{tg.dashboard}">Open dashboard</a>' if tg.dashboard else ""))
            print(f"Done. {len(added)} items added.")
            return

        tracker.reload_unverifiable_history()
        tracker.recheck_name_rejections()
        pending = [b for b in tracker.banks if b not in tracker.state["history_loaded"]]
        if pending:
            hist = tracker.history(pending, args.months, screener)
            if hist:
                tg.send(f"📚 History loaded: <b>{len(hist)}</b> past AI initiatives added to the dashboard."
                        + (f'\n<a href="{tg.dashboard}">Open dashboard</a>' if tg.dashboard else ""))
        added = tracker.update(screener)
        fresh = [i for i in added if i["date"] >= (today() - dt.timedelta(days=30)).isoformat()]
        tg.notify(fresh)
        print(f"Done. {len(added)} new items ({len(fresh)} recent, sent to Telegram).")

        # AI implementations disclosed in the banks' own annual reports (separate source type, tagged to the bank)
        reports = annual_reports.AnnualReports(tracker.banks, tracker.state, tracker.checker, CATEGORY_GUIDE, today(), now_iso)
        tracker.news["items"] = reports.repair_merged(tracker.news["items"])
        reports.mark_all_for_reread()
        reports.fix_dates(tracker.news["items"])
        reports.retry_missing_now()
        try:
            ar_added = reports.run(tracker.rejected)
        except FatalAPIError:
            raise
        except Exception as exc:   # never lose the bank-news run over this source
            print(f"  ! annual reports failed: {exc!r}", file=sys.stderr)
            ar_added = []
        if reports.replaced:   # reports read again: their new items replace the old ones
            new_ids = {id(a) for a in ar_added}
            tracker.news["items"] = [i for i in tracker.news["items"] if not (
                i.get("source_type") == "annual_report" and (i["bank_id"], i["report"]["year"]) in reports.replaced
                and id(i) not in new_ids)]
        if ar_added:
            tracker.news["items"] += ar_added
            tracker.dedupe_news()
            live = {id(i) for i in tracker.news["items"]}
            ar_added = [a for a in ar_added if id(a) in live]
        reports.export(ROOT / "data" / "annual_reports.json")
        tracker.save()
        tg.notify_reports(ar_added)
        print(f"Annual reports: {len(ar_added)} AI disclosures added.")

        # AI use cases (Use cases tab): tag each item once with use case, channel and status
        try:
            n = usecases.tag_all(tracker.news["items"], tracker.banks, tracker.checker.ask)
            if n:
                print(f"Use cases: {n} items tagged "
                      f"({sum(1 for i in tracker.news['items'] if i.get('use_cases'))} items with a use case).")
                tracker.save()
        except FatalAPIError:
            raise
        except Exception as exc:   # never lose the run over this
            print(f"  ! use-case tagging failed: {exc!r}", file=sys.stderr)

        # GCC Banking Sector Insights (studies, rankings, regulation … about AI across GCC banks)
        sec = sector.Sector(ROOT, tracker.banks, tracker.state, tracker.news["items"], tracker.checker, gnews,
                            {"similar": similar, "key_of": key_of}, today(), now_iso)
        first_load = not tracker.state.get("sector_history")
        try:
            sec_added = sec.run()
        except FatalAPIError:
            raise
        except Exception as exc:   # never lose the bank-news run over this section
            print(f"  ! sector insights failed: {exc!r}", file=sys.stderr)
            sec_added = []
        finally:
            tracker.save()
        tg.notify_sector(sec_added, first_load, tracker.countries)
        print(f"Sector insights: {len(sec_added)} new ({len(sec.data['items'])} in the last 12 months).")

        end = digest.due(DIGESTS, digest.qatar_today())   # Sundays: the week that ended yesterday
        if end:
            weekly_digest(tracker, tg, end)
    except FatalAPIError as exc:
        tracker.save()
        tg.send(f"⚠️ <b>AI Pulse Monitor stopped</b>\n{html.escape(str(exc))}.\n"
                "Top up credits at console.anthropic.com → Billing; the next run continues where it stopped.")
        sys.exit(f"Stopped: {exc}")


if __name__ == "__main__":
    main()
