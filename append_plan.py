"""Local adapter for insta360-edit batch.py plan.json. Dry run by default."""
import argparse
import hashlib
import json
from pathlib import Path

import server
from append_clips import Episode


def run(project_id, revision, rows, confirm_name=None, expected=None):
    episodes = [
        Episode(source=r["source"], start=r["start"], end=r["end"], mode=r["mode"],
                keys=r["keys"], title=f'{i:02} {r["title"]} Э{r["aesthetic"]} С{r["event"]}')
        for i, r in enumerate(rows, 1)
    ]
    plan = server.plan_append(project_id, revision, episodes)
    for row, clip in zip(rows, plan["clips"], strict=True):
        if any(row[k] != clip[k] for k in ("startFrame", "frameCount")):
            raise ValueError("Timeline changed or wrong FPS. Merge again.")
    _, (_, _, checks, files) = server.APPENDS[plan["plan_id"]]
    payload = [project_id, revision, rows, {str(k): v for k, v in (checks | files).items()}]
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    if confirm_name is None and expected is None:
        plan.pop("plan_id")
        plan.pop("expires_in_seconds")
        return dict(**plan, dry_run=True, fingerprint=digest)
    if digest != expected or not confirm_name:
        raise ValueError("Provide exact name and unchanged dry-run fingerprint")
    return server.append_clips(plan["plan_id"], project_id, confirm_name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("project_id")
    parser.add_argument("revision")
    parser.add_argument("plan", type=Path)
    parser.add_argument("--commit", metavar="EXACT_PROJECT_NAME")
    parser.add_argument("--fingerprint")
    args = parser.parse_args()
    print(json.dumps(run(args.project_id, args.revision, json.loads(args.plan.read_text()),
                         args.commit, args.fingerprint), ensure_ascii=False))
