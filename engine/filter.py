import re

from .mentions import excluded


def is_negated(text, position):
    before = text[max(0, position - 120) : position]
    current_part = re.split(r"[.!?;:\n]", before)[-1]
    return bool(re.search(r"\bне\b", current_part))


def run(db, rules):
    """Берём только new. Отсев завершает обработку, прошедшие записи забирает парсер."""
    rows = db.execute(
        "SELECT * FROM news WHERE status='new' FOR UPDATE SKIP LOCKED"
    ).fetchall()

    for row in rows:
        title = row["title"] or ""
        body = row["body"] or ""
        text = (title + "\n" + body).casefold()

        matches = []
        diagnostics = []

        for rule_name, rule in rules.items():
            keyword_hits = []

            for word in rule.get("keywords", []):
                word_lower = word.casefold()

                for found in re.finditer(re.escape(word_lower), text):
                    if not is_negated(text, found.start()):
                        keyword_hits.append(word)
                        break

            pattern = rule.get("pattern")
            all_pattern_hits = (
                list(re.finditer(pattern, text, re.IGNORECASE)) if pattern else []
            )
            if rule_name in ("contract", "revenue_growth") and all_pattern_hits:
                kept = []
                for hit in all_pattern_hits:
                    sentence = (
                        re.split(r"[.!?;\n]", text[: hit.start()])[-1]
                        + re.split(r"[.!?;\n]", text[hit.start() :])[0]
                    )
                    if not excluded(rule_name, sentence, title + " " + body[:240]):
                        kept.append(hit)
                if not kept:
                    diagnostics.append(
                        "Спортивный контракт"
                        if rule_name == "contract"
                        else "Общий товарооборот"
                    )
                all_pattern_hits = kept
            pattern_hits = [
                found
                for found in all_pattern_hits
                if not is_negated(text, found.start())
            ]

            if pattern_hits:
                reasons = ["совпала фраза действия"]

                if keyword_hits:
                    reasons.append("слова: " + ", ".join(keyword_hits))

                if rule.get("why"):
                    reasons.append("почему событие важно: " + rule["why"])

                matches.append(f"{rule_name} ({'; '.join(reasons)})")

            elif all_pattern_hits:
                matches.append(
                    f"{rule_name} (фраза найдена, есть отрицание; передано на проверку)"
                )

            elif keyword_hits:
                diagnostics.append(
                    f"{rule_name}: найдены слова "
                    + ", ".join(keyword_hits)
                    + ", но фраза действия не совпала"
                )

        if not matches and not diagnostics:
            diagnostics.append("Не найдены слова и фразы из правил")

        db.execute(
            "UPDATE news SET status=%s,keywords=%s WHERE id=%s",
            (
                "accepted" if matches else "parsed",
                "; ".join(matches)
                if matches
                else "Отсеяно · " + "; ".join(diagnostics),
                row["id"],
            ),
        )
