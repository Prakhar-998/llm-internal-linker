"""Google Sheets access.

MasterSheet: opened with a READ-ONLY scope. The bot can never write to it, and the service
account should also only be a Viewer on it, so there are two independent guards.

Control sheet: a separate sheet the bot owns, used for run state and a review log of every edit.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials

READONLY_SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
WRITE_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

MONTH_TAB = re.compile(r"^[A-Z][a-z]{2,4}'\d{2}$")  # Aug'26, Sept'26, Oct'26 ...
POST_ID = re.compile(r"[?&]post=(\d+)")

PROCESSED_TAB = "Processed"
CHANGES_TAB = "Changes"
PROCESSED_HEADER = ["post_id", "title", "category", "status", "links_added", "dry_run", "run_at", "notes",
                    "mode", "url"]   # new columns go at the end so older rows stay aligned
LINK_CHECKS_TAB = "Link Checks"
LINK_CHECKS_HEADER = ["post_id", "title", "url", "linked_at", "checked_at", "links_added",
                      "links_still_present", "missing_targets"]
CHANGES_HEADER = ["post_id", "title", "block_index", "target_url", "anchor", "target_type",
                  "score", "original_sentence", "rewritten_sentence", "dry_run", "run_at"]


@dataclass
class SheetRow:
    tab: str
    topic: str
    primary_keyword: str
    content_status: str
    publishing_status: str
    draft_link: str
    live_link: str
    wp_categories: list[str]

    @property
    def post_id(self) -> int | None:
        m = POST_ID.search(self.draft_link or "")
        return int(m.group(1)) if m else None


def _client(service_account_json: str, scopes: list[str]) -> gspread.Client:
    info = json.loads(service_account_json)
    creds = Credentials.from_service_account_info(info, scopes=scopes)
    return gspread.authorize(creds)


def _pick(row: dict, names) -> str:
    if isinstance(names, str):
        names = [names]
    for n in names:
        val = row.get(n.strip().lower())
        if val:
            return str(val).strip()
    return ""


def parse_tab(tab_name: str, values: list[list[str]], cols: dict) -> list[SheetRow]:
    """Turn a tab's raw grid into SheetRows. Pure function, so it is unit-testable offline."""
    if not values:
        return []
    header = [h.strip().lower() for h in values[0]]   # tabs differ in casing ("Live link" vs "Live Link")
    rows = []
    for raw in values[1:]:
        row = {header[i]: (raw[i] if i < len(raw) else "") for i in range(len(header)) if header[i]}
        topic = _pick(row, cols["topic"])
        if not topic:
            continue
        cats = [c for c in (_pick(row, cols["wp_category"]), _pick(row, cols["wp_category_2"])) if c]
        rows.append(SheetRow(
            tab=tab_name,
            topic=topic,
            primary_keyword=_pick(row, cols["primary_keyword"]),
            content_status=_pick(row, cols["content_status"]),
            publishing_status=_pick(row, cols["publishing_status"]),
            draft_link=_pick(row, cols["draft_link"]),
            live_link=_pick(row, cols["live_link"]).rstrip("`").strip(),
            wp_categories=cats,
        ))
    return rows


class MasterSheet:
    """Read-only view of the writers' MasterSheet."""

    def __init__(self, service_account_json: str, sheet_id: str, settings: dict):
        self._book = _client(service_account_json, READONLY_SCOPES).open_by_key(sheet_id)
        self._ms = settings["mastersheet"]

    def rows(self) -> list[SheetRow]:
        out: list[SheetRow] = []
        wanted = set(self._ms.get("extra_tabs") or [])
        for ws in self._book.worksheets():
            if (self._ms.get("auto_detect_month_tabs") and MONTH_TAB.match(ws.title)) or ws.title in wanted:
                out.extend(parse_tab(ws.title, ws.get_all_values(), self._ms["columns"]))
        return out


def ensure_tab(book, title: str, header: list[str]):
    """Get a worksheet by name, creating it (with its header row) if it doesn't exist."""
    try:
        ws = book.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = book.add_worksheet(title=title, rows=1000, cols=len(header))
    if ws.row_values(1) != header:
        ws.update(range_name="A1", values=[header])
    return ws


class ControlSheet:
    """The bot's own sheet: which posts are done, and a reviewable log of every rewrite."""

    def __init__(self, service_account_json: str, sheet_id: str):
        self._book = _client(service_account_json, WRITE_SCOPES).open_by_key(sheet_id)
        self.processed = self._ensure(PROCESSED_TAB, PROCESSED_HEADER)
        self.changes = self._ensure(CHANGES_TAB, CHANGES_HEADER)
        self.link_checks = self._ensure(LINK_CHECKS_TAB, LINK_CHECKS_HEADER)

    def _ensure(self, title: str, header: list[str]):
        return ensure_tab(self._book, title, header)

    def processed_records(self) -> list[dict]:
        return self.processed.get_all_records()

    def done_post_ids(self, statuses=("linked",)) -> set[int]:
        """Posts already handled for real (live runs only; dry runs don't count, so they re-run
        once live). Drafts: "linked". Backfill also treats "no_links" as done."""
        done = set()
        for rec in self.processed_records():
            if str(rec.get("status")) in statuses and not _truthy(rec.get("dry_run")):
                try:
                    done.add(int(rec["post_id"]))
                except (TypeError, ValueError):
                    pass
        return done

    def error_history(self) -> dict[int, tuple[int, str]]:
        """{post_id: (live errors so far, run_at of the latest one)}, counted since the post's last
        successful run, so an old error doesn't hold back a post that has worked since."""
        out: dict[int, tuple[int, str]] = {}
        for rec in sorted(self.processed_records(), key=lambda r: str(r.get("run_at", ""))):
            if _truthy(rec.get("dry_run")):
                continue
            try:
                pid = int(rec["post_id"])
            except (TypeError, ValueError):
                continue
            st = str(rec.get("status"))
            if st == "error":
                n, _ = out.get(pid, (0, ""))
                out[pid] = (n + 1, str(rec.get("run_at", "")))
            elif st in ("linked", "no_links"):
                out.pop(pid, None)
        return out

    def retry_post_ids(self, max_errors: int = 5) -> dict[int, str]:
        """Posts whose latest LIVE attempt didn't finish: {post_id: why}. "error" (Gemini quota,
        network) and "retry_later" (edited while linking), or "skipped" because the team published
        the draft before the bot got to it. A post that has errored `max_errors` times is left
        alone (it needs a look)."""
        latest: dict[int, dict] = {}
        errors: dict[int, int] = {}
        for rec in self.processed_records():
            if _truthy(rec.get("dry_run")):
                continue
            try:
                pid = int(rec["post_id"])
            except (TypeError, ValueError):
                continue
            if str(rec.get("status")) == "error":
                errors[pid] = errors.get(pid, 0) + 1
            if pid not in latest or str(rec.get("run_at", "")) >= str(latest[pid].get("run_at", "")):
                latest[pid] = rec
        out = {}
        for pid, rec in latest.items():
            st, notes = str(rec.get("status")), str(rec.get("notes", ""))
            if errors.get(pid, 0) >= max_errors:
                continue
            if st in ("error", "retry_later") or (st == "skipped" and "publish" in notes):
                out[pid] = st
        return out

    def _backfill_dry_runs(self) -> dict[int, str]:
        """{post_id: run_at of its latest backfill DRY run}."""
        out: dict[int, str] = {}
        for rec in self.processed_records():
            if str(rec.get("mode")) != "backfill" or not _truthy(rec.get("dry_run")):
                continue
            try:
                pid = int(rec["post_id"])
            except (TypeError, ValueError):
                continue
            if str(rec.get("run_at", "")) >= out.get(pid, ""):
                out[pid] = str(rec.get("run_at", ""))
        return out

    def dry_run_post_ids(self) -> set[int]:
        return set(self._backfill_dry_runs())

    def reviewed_edits(self, post_id: int) -> list[dict] | None:
        """The links proposed by this post's latest backfill dry run, as they stand in the Changes tab
        now (rows deleted there count as rejected). None if the post has never had a dry run."""
        run_at = self._backfill_dry_runs().get(int(post_id))
        if not run_at:
            return None
        try:
            end = datetime.strptime(run_at, "%Y-%m-%d %H:%M UTC")
        except ValueError:
            return None
        start = end - timedelta(minutes=5)       # Changes rows are written just before the Processed row
        rows = []
        for rec in self.changes.get_all_records():
            if str(rec.get("post_id")) != str(post_id) or not _truthy(rec.get("dry_run")):
                continue
            try:
                at = datetime.strptime(str(rec.get("run_at", "")), "%Y-%m-%d %H:%M UTC")
            except ValueError:
                continue
            if start <= at <= end:
                rows.append(rec)
        return rows

    def log_post(self, post_id, title, category, status, links_added, dry_run, notes="",
                 mode="draft", url=""):
        self.processed.append_row(
            [post_id, title, category, status, links_added, dry_run, _now(), notes, mode, url],
            value_input_option="RAW")

    def live_links(self) -> dict[int, dict]:
        """Links actually written to WordPress (not dry runs), grouped by post:
        {post_id: {"title", "urls": set, "linked_at": "YYYY-MM-DD HH:MM UTC"}} (latest live run)."""
        out: dict[int, dict] = {}
        for rec in self.changes.get_all_records():
            if _truthy(rec.get("dry_run")):
                continue
            try:
                pid = int(rec["post_id"])
            except (TypeError, ValueError):
                continue
            entry = out.setdefault(pid, {"title": rec.get("title", ""), "urls": set(), "linked_at": ""})
            if str(rec.get("run_at", "")) >= entry["linked_at"]:
                entry["linked_at"] = str(rec.get("run_at", ""))
            entry["urls"].add(str(rec.get("target_url", "")))
        return out

    def anchor_usage(self) -> dict:
        """How often each anchor -> page pair has gone live across the blog (dry runs excluded)."""
        from .text import anchor_key
        out: dict = {}
        for rec in self.changes.get_all_records():
            if _truthy(rec.get("dry_run")) or not rec.get("anchor"):
                continue
            k = anchor_key(str(rec["anchor"]), str(rec.get("target_url", "")))
            out[k] = out.get(k, 0) + 1
        return out

    def checked_post_ids(self) -> set[int]:
        ids = set()
        for rec in self.link_checks.get_all_records():
            try:
                ids.add(int(rec["post_id"]))
            except (TypeError, ValueError):
                pass
        return ids

    def log_link_check(self, row: list):
        self.link_checks.append_row(row, value_input_option="RAW")

    def log_changes(self, rows: list[list]):
        if rows:
            self.changes.append_rows(rows, value_input_option="RAW")


def _truthy(v) -> bool:
    return str(v).strip().upper() in ("TRUE", "1", "YES")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


AUDIT_SUMMARY_TAB = "Audit Summary"
AUDIT_LINKS_TAB = "Audit Links"
AUDIT_SUMMARY_HEADER = ["run_id", "run_at", "post_title", "post_url", "category", "primary_keyword", "words",
                        "link_budget", "existing_internal", "existing_external", "new_links_planned",
                        "new_links_proposed", "sentences_left_unchanged", "rejected", "model", "notes"]
AUDIT_LINKS_HEADER = ["run_id", "post_title", "post_url", "anchor", "target_title", "target_url",
                      "target_type", "category_match", "score", "sentence_changed",
                      "original_sentence", "proposed_sentence"]


class AuditSheet:
    """Audit results on live posts: proposals only, nothing is applied anywhere.
    Two tabs in the control sheet, built to be shown to the team as-is."""

    def __init__(self, service_account_json: str, sheet_id: str):
        book = _client(service_account_json, WRITE_SCOPES).open_by_key(sheet_id)
        self.summary = ensure_tab(book, AUDIT_SUMMARY_TAB, AUDIT_SUMMARY_HEADER)
        self.links = ensure_tab(book, AUDIT_LINKS_TAB, AUDIT_LINKS_HEADER)

    def append(self, summary_row: list, link_rows: list[list]):
        self.summary.append_row(summary_row, value_input_option="RAW")
        if link_rows:
            self.links.append_rows(link_rows, value_input_option="RAW")
