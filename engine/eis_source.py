"""Scheduled collection of published 44-FZ contracts."""

import json
import os
from datetime import datetime, timedelta

from .contracts import Publication
from .demand import META
from .eis_week import MOSCOW, PAGE_SIZE, contract_page, publications
from .source_adapters import Collected, Page


class EisApiAdapter:
    def __init__(self, cfg, download):
        self.source = cfg["name"]
        self.region = cfg["region"]
        self.lookback = timedelta(hours=cfg.get("lookback_hours", 168))
        self.overlap = timedelta(minutes=10)
        self.download = download
        self.token = os.environ.get("GOSPLAN_API_KEY")
        host = "v2.gosplan.info" if self.token else "v2test.gosplan.info"
        self.entrypoint = f"https://{host}/fz44/contracts?region={self.region}"

    def start_cursor(self, saved=None):
        end = datetime.now(MOSCOW)
        if not saved:
            return json.dumps([str(end - self.lookback), str(end), 0])
        _, previous_end, offset = json.loads(saved)
        if offset is not None:
            return saved
        lower = min(end, datetime.fromisoformat(previous_end)) - self.overlap
        return json.dumps([str(lower), str(end), 0])

    def page(self, cursor):
        lower, upper, offset = json.loads(cursor)
        start, end = datetime.fromisoformat(lower), datetime.fromisoformat(upper)
        records = contract_page(
            self.download, start, end, self.region, offset, self.token
        )
        items, _ = publications(records, start.date(), end.date(), self.source)
        if self.token:
            # Never attach a price from another revision of the same contract.
            indexed = {}
            for row in records:
                if isinstance(row, dict) and isinstance(row.get("reg_num"), str):
                    key = row["reg_num"]
                    if indexed.setdefault(key, row) != row:
                        indexed[key] = {}
            for item in items:
                raw = indexed[item["case_ref"].split(":")[-1]]
                if raw.get("purchase_number") and isinstance(raw.get("okpd2"), list):
                    item["body"] += META + json.dumps(
                        {
                            "notice": raw["purchase_number"],
                            "contract_id": raw["reg_num"],
                            "amount": str(raw["price"]),
                            "region": self.region,
                            "codes": raw["okpd2"],
                            "suppliers": raw["suppliers"],
                            "text": raw.get("subject") or item["title"],
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
        if not self.token:
            # Test records must neither inherit production trust nor reserve
            # the canonical URL when the same contract arrives in production.
            for item in items:
                item["source"] += "-test"
                item["url"] += "#gosplan-test"
                item["case_ref"] = "test:" + item["case_ref"]
        collected = [Collected(Publication.model_validate(item)) for item in items]
        if len(records) == PAGE_SIZE:
            return Page(
                collected,
                json.dumps([lower, upper, offset + PAGE_SIZE]),
                skipped=len(records) - len(items),
            )
        return Page(
            collected,
            skipped=len(records) - len(items),
            success_cursor=json.dumps([lower, upper, None]),
        )
