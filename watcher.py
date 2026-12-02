#!/usr/bin/env python3
"""Watch LinkedIn for new matching jobs and notify via Telegram.

Local always-on (own PC / Raspberry Pi, residential IP):
    export TELEGRAM_BOT_TOKEN=123:abc
    export TELEGRAM_CHAT_ID=123456789
    python3 watcher.py --loop --interval 300

One-shot, for cron / GitHub Actions:
    python3 watcher.py --once

Without Telegram credentials it just prints new jobs to stdout.
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request

import app as jf

STATE_FILE = os.path.join(jf.BASE_DIR, ".seen.json")


def load_seen():
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return set()
    if isinstance(raw, list):
        return {str(item) for item in raw}
    if isinstance(raw, dict):
        return {str(item) for item in raw.get("seen", [])}
    return set()


def save_seen(seen):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"seen": sorted(seen)}, fh, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def tg_escape(text):
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def send_text(token, chat_id, text):
    payload = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "false",
        }
    ).encode()
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=payload
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status == 200
    except Exception as exc:  # noqa: BLE001
        print(f"[watcher] Telegram error: {exc}", file=sys.stderr)
        return False


def test_telegram():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print(
            "Setează TELEGRAM_BOT_TOKEN și TELEGRAM_CHAT_ID "
            "(ex: export TELEGRAM_BOT_TOKEN=...).",
            file=sys.stderr,
        )
        return 2
    ok = send_text(
        token,
        chat_id,
        "✅ <b>Job Finder</b>: test reușit. Notificările ajung pe telefon.",
    )
    print(
        "Telegram: mesaj trimis." if ok else "Telegram: trimitere eșuată.",
        file=sys.stderr,
    )
    return 0 if ok else 1


def send_telegram(token, chat_id, job):
    lines = [
        f"<b>{tg_escape(job.get('title'))}</b>",
        f"{tg_escape(job.get('company'))} · {tg_escape(job.get('location'))}",
    ]
    if job.get("date"):
        lines.append(f"Postat: {job['date']}")
    if job.get("min_years") == 0:
        lines.append("Fără experiență cerută")
    lines.append(job.get("url", ""))
    text = "\n".join(lines)
    return send_text(token, chat_id, text)


def deliver(token, chat_id, job):
    if not token or not chat_id:
        print(
            f"[watcher] NEW: {job.get('title')} | {job.get('company')} | "
            f"{job.get('location')} | {job.get('url')}"
        )
        return True
    return send_telegram(token, chat_id, job)


def collect_new(
    keywords, location, days, english_only, no_experience, seen, level="entry"
):
    keywords = (keywords or "").strip()
    relaxed = not keywords
    tpr = f"r{days * 86400}" if days else ""
    tokens = jf.query_tokens(keywords) if not relaxed else set()
    exclude_senior = relaxed or ("senior" not in tokens and "lead" not in tokens)

    pages = []
    errors = []
    queries = []
    if relaxed:
        if level == "any":
            try:
                pages.append(jf.fetch_search_page(location, tpr))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"search: {exc}")
        else:
            queries = jf.LEVEL_QUERIES.get(level, jf.LEVEL_QUERIES[jf.DEFAULT_LEVEL])
    else:
        queries = [q.strip() for q in keywords.split(",") if q.strip()][:6]
        if not queries:
            queries = [keywords]

    for query in queries:
        try:
            pages.append(jf.fetch_page(query, location, 0, tpr))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{query}: {exc}")

    candidates = {}
    for page in pages:
        for job in jf.parse_cards(page):
            job_id = job["id"]
            if job_id in seen or job_id in candidates:
                continue
            if jf.should_hide(job):
                continue
            if not jf.location_matches(job["location"], location):
                continue
            if not jf.is_recent(job["date"], days):
                continue
            if not relaxed and not jf.title_relevant(job["title"], tokens):
                continue
            if exclude_senior and jf.SENIOR_RE.search(jf.normalize(job["title"])):
                continue
            if jf.OTHER_LANG_TITLE_RE.search(jf.normalize(job["title"])) and not any(
                token in tokens
                for token in (
                    "german",
                    "french",
                    "spanish",
                    "italian",
                    "dutch",
                    "portuguese",
                    "polish",
                    "hungarian",
                )
            ):
                continue
            candidates[job_id] = job

    kept, filtered_ids = [], set()
    for job in sorted(
        candidates.values(), key=lambda item: (item["date"], item["title"]), reverse=True
    ):
        job, reason = jf.enrich_job(job, english_only, no_experience)
        if job.get("description_status") == "error":
            continue  # verification failed, retry next run
        if reason:
            filtered_ids.add(job["id"])
        else:
            kept.append(job)
    jf.save_detail_cache()
    return kept, filtered_ids, errors


def run_once(args):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    seen = load_seen()

    kept, filtered_ids, errors = collect_new(
        args.keywords,
        args.location,
        args.days,
        not args.allow_other_languages,
        not args.allow_experience,
        seen,
        args.level,
    )
    if errors:
        print("[watcher] erori: " + "; ".join(errors), file=sys.stderr)

    new_jobs = [job for job in kept if job["id"] not in seen]

    if args.seed:
        seen.update(job["id"] for job in kept)
        seen.update(filtered_ids)
        save_seen(seen)
        print(
            f"[watcher] seed: {len(kept)} potrivite, {len(filtered_ids)} filtrate, "
            "fără notificări."
        )
        return 0

    sent, failed = 0, 0
    for job in new_jobs:
        if deliver(token, chat_id, job):
            seen.add(job["id"])
            sent += 1
        else:
            failed += 1
        time.sleep(0.4)

    seen.update(filtered_ids)
    save_seen(seen)
    print(
        f"[watcher] {len(new_jobs)} noi, {sent} trimise, {failed} eșuate, "
        f"{len(filtered_ids)} filtrate."
    )
    return 0 if failed == 0 else 1


def build_parser():
    parser = argparse.ArgumentParser(description="Watch LinkedIn jobs and notify.")
    parser.add_argument(
        "--keywords", default=os.environ.get("JOBS_KEYWORDS", "")
    )
    parser.add_argument(
        "--location", default=os.environ.get("JOBS_LOCATION", jf.DEFAULT_LOCATION)
    )
    parser.add_argument(
        "--level", default=os.environ.get("JOBS_LEVEL", jf.DEFAULT_LEVEL)
    )
    parser.add_argument(
        "--days", type=int, default=int(os.environ.get("JOBS_DAYS", "1"))
    )
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--loop", action="store_true", help="run forever locally")
    parser.add_argument("--once", action="store_true", help="single run (cron)")
    parser.add_argument(
        "--seed", action="store_true", help="mark current jobs as seen, no notify"
    )
    parser.add_argument(
        "--test", action="store_true", help="send a Telegram test message"
    )
    parser.add_argument("--allow-other-languages", action="store_true")
    parser.add_argument("--allow-experience", action="store_true")
    return parser


def main():
    args = build_parser().parse_args()
    if args.test:
        return test_telegram()
    jf.load_detail_cache()
    jf.load_archived()
    if args.loop and args.once:
        print("Alege --loop sau --once, nu ambele.", file=sys.stderr)
        return 2
    if args.days < 1:
        args.days = 1

    if args.loop:
        while True:
            try:
                run_once(args)
            except Exception as exc:  # noqa: BLE001
                print(f"[watcher] eroare: {exc}", file=sys.stderr)
            args.seed = False
            time.sleep(max(30, args.interval))
    return run_once(args)


if __name__ == "__main__":
    sys.exit(main())
