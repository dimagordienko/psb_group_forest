"""Read-only smoke check for a fresh installation with the bundled archive enabled."""

import argparse
import json
from urllib.request import urlopen


def inspect(port):
    def get(path):
        with urlopen(f"http://127.0.0.1:{port}" + path, timeout=45) as response:
            return json.load(response)

    stats = get("/api/stats?scope=direct")
    archive = get("/api/client/triggers?dataset=archive")
    old = get("/api/client/triggers?dataset=archive&policy=recorded")
    demo = get("/api/client/triggers?dataset=demo")
    prospects = get("/api/client/prospects?dataset=history")["regional"][
        "opportunities"
    ]
    early = get("/early-archive.json")
    if not all([archive, old, demo, prospects, early.get("at")]):
        raise ValueError("Не заполнены архив, демо, гипотезы или ранние сигналы")
    if any(r["origin"] == "Рабочий поток" for r in archive):
        raise ValueError("Смешаны архив и рабочий поток")
    result = {
        "archive_current": len(archive),
        "archive_recorded": len(old),
        "events": len({r["event_key"] for r in archive}),
        "demo": len(demo),
        "monthly_hypotheses": len(prospects),
        "early_archive": early["at"],
        "registry": stats["registry"],
    }
    for source in ("rbc", "eis"):
        outcome = stats[source + "_outcomes"]
        trace = get("/run/" + outcome["run"])
        timing = get("/timing/" + outcome["run"])
        if len(trace["news"]) != sum(outcome["counts"].values()) or not timing:
            raise ValueError("Неполный журнал " + source)
        result[source] = outcome["counts"]
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--port", type=int, default=8080)
    print(json.dumps(inspect(cli.parse_args().port), ensure_ascii=False, indent=2))
