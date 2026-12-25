"""Compare cumulative VK exports with tracked posts without inventing timed labels."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

GROUPS = {133335843: "golos", 76091195: "zhest"}
TZ = timezone(timedelta(hours=6))


def normalize(text):
    return " ".join(str(text or "").casefold().replace("ё", "е").split())


def build_report(db_path: Path, output: Path) -> dict:
    from ml_model import TEXT_GROUPS

    report = {"version": 1, "generated_at": datetime.now(TZ).isoformat(), "audiences": {}}
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        for group, audience in GROUPS.items():
            index = defaultdict(list)
            for row in db.execute("SELECT observation_id,member_posts_json,published_at FROM observations WHERE audience=?", (audience,)):
                posts = json.loads(row["member_posts_json"] or "[]")
                if len(posts) != 1 or not row["published_at"]:
                    continue
                post = posts[0].get("post", posts[0])
                text = normalize(post.get("text"))
                if len(text) >= 60:
                    day = datetime.fromtimestamp(row["published_at"], TZ).date()
                    index[text[:60]].append((row["observation_id"], day, text))
            files = db.execute("SELECT id FROM vk_export_files WHERE group_id=? AND kind='posts' ORDER BY imported_at DESC,id DESC", (group,)).fetchall()
            selected = None
            for file in files:
                first = db.execute("SELECT raw_json FROM vk_export_rows WHERE file_id=? LIMIT 1", (file["id"],)).fetchone()
                if first and "\u041e\u043f\u0438\u0441\u0430\u043d\u0438\u0435" in json.loads(first[0]):
                    selected = file["id"]
                    break
            if selected is None:
                report["audiences"][audience] = {"status": "no_post_content"}
                continue
            matches, counts = [], Counter()
            for row in db.execute("SELECT raw_json,metrics_json FROM vk_export_rows WHERE file_id=?", (selected,)):
                raw, metrics = json.loads(row[0]), json.loads(row[1])
                text = normalize(raw.get("Описание"))
                try:
                    day = datetime.strptime(raw.get("Дата", ""), "%d.%m.%Y").date()
                except ValueError:
                    counts["invalid_date"] += 1
                    continue
                options = [(oid, d, t) for oid, d, t in index.get(text[:60], [])
                           if len(text) >= 60 and abs((day - d).days) <= 1]
                counts["rows"] += 1
                if len(options) != 1:
                    counts["ambiguous" if options else "unmatched"] += 1
                    continue
                oid, _, full = options[0]
                matches.append((oid, full, metrics))
            frequency = Counter(oid for oid, _, _ in matches)
            values = defaultdict(lambda: defaultdict(list))
            for oid, text, metrics in matches:
                if frequency[oid] != 1:
                    counts["ambiguous"] += 1
                    continue
                counts["matched"] += 1
                topics = ["all"] + [key for key, words in TEXT_GROUPS.items() if any(w in text for w in words)]
                for topic in topics:
                    for metric, value in metrics.items():
                        if isinstance(value, (int, float)):
                            values[topic][metric].append(value)
            report["audiences"][audience] = {
                "file_id": selected, "counts": dict(counts),
                "cumulative_medians": {topic: {metric: {"median": median(v), "n": len(v)}
                    for metric, v in metrics.items()} for topic, metrics in values.items()},
            }
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix(".tmp")
    temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(output)
    return report
