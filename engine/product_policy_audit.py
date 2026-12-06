"""Compare saved client recommendations on exactly one frozen input. No DB writes."""

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from .rules import PRODUCT_POLICY, current_policy, historical_product
from .scoring import tax_materiality


def audit(path):
    raw = path.read_bytes()
    before = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(before, list):
        raise TypeError(
            "Ожидается массив записей из /api/client/triggers?policy=recorded"
        )
    policy = current_policy()
    after = []
    removed = Counter()
    for row in before:
        updated = historical_product(row, policy)
        if updated is None:
            removed[row["product"]] += 1
        else:
            after.append(updated)

    def counts(rows):
        return {
            "rows": len(rows),
            "events": len({r["event_key"] for r in rows}),
            "by_type": dict(sorted(Counter(r["event_type"] for r in rows).items())),
        }

    tax = [tax_materiality(r) for r in after if r["event_type"] == "tax"]
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "product_policy": PRODUCT_POLICY,
        "before": counts(before),
        "current_view": counts(after),
        "unassessed_rows_in_current_view": sum(
            r["policy_view"] == "unassessed" for r in after
        ),
        "removed_products": dict(sorted(removed.items())),
        "tax": {
            "source_amount_known": sum(r["total_rub"] is not None for r in tax),
            "relative_burden_known": sum(r["debt_to_revenue"] is not None for r in tax),
        },
    }


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("input", type=Path)
    print(json.dumps(audit(cli.parse_args().input), ensure_ascii=False, indent=2))
