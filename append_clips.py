"""Offline append for Studio 6.1.2. No window access or media imports."""
import copy
import fcntl
import math
import os
import shutil
import tempfile
import time
from contextlib import ExitStack
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

import media
import projects as s

# Native 16:9 Studio 6.1.2 distance and vertical FOV in radians.
PRESETS = {"Ultra": (0.95, 0.8683587715613265), "Dewarp": (0.4, 1.1811122659621356)}


class CameraKey(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    offset_frames: int = Field(ge=0, strict=True)
    pan: float = Field(ge=-360, le=360)
    tilt: float = Field(ge=-90, le=90)
    roll: float = Field(default=0, ge=-180, le=180)


class Episode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)
    title: str = Field(min_length=1, max_length=200)
    mode: Literal["Ultra", "Dewarp"]
    keys: list[CameraKey] = Field(min_length=1, max_length=256)


def album(path):
    file = path.parent / "project_album_info.data"
    data, revision = s.read(file)
    urls = sorted({n["media_card_uuid"] for n in data["album_tree"]["nodes"]
                   if n.get("type") == "Footage"})
    return file, revision, urls


def catalog(path, urls):
    root = path.parent.parent.parent / "FootageProject"
    mapping = root / "footage_mapping_index.json"
    data, digest = s.read(mapping)
    found = {u: [] for u in urls}
    for entry in data["entries"]:
        for item in entry["media_instances"]:
            u = item.get("media_id")
            if u not in found or item.get("is_cloud") or item.get("source_paths") != [u]:
                continue
            folder = Path(item["project_dir"])
            if folder.parent == root and folder.resolve() == folder:
                found[u].append(folder / "footage_project.insprj")
    return found, mapping, digest


def inventory(project_id):
    p, revision, path = s.load(project_id)
    _, _, urls = album(path)
    found, _, _ = catalog(path, urls)
    records = []
    for url in urls:
        row = dict(source=url, available=False, templates=len(found[url]))
        try:
            file = media.local(url, {".insv"})
            proxy = media.proxy_for(file)
            row.update(available=True, proxy=str(proxy) if proxy != file else None)
        except (OSError, ValueError) as exc:
            row["error"] = str(exc)
        records.append(row)
    return dict(**s.summary(p), revision=revision, media=records)


def template(file, url, fps):
    data, digest = s.read(file)
    if data["id"] != url or len(data["projects"]) != 1:
        raise ValueError(f"Ambiguous footage settings: {url}")
    c = data["projects"][0]["clip"]
    if (c["url"] != url or c["type"] != 1 or c["subtype"] != 1 or c["viewType"] != 0
            or c["ratio"] != 8 or c["aspect_ratio_info"]["current_aspect_ratio"] != 8
            or not s.simple(c, c["fps"]) or c["deep_track"]["deep_track_list"]
            or c["head_track"]["head_track_list"] or c["key_frame_track"]
            or c["leftTrim"] or c["rightTrim"] or c["camera_movement"]["camera_movement_models"]):
        raise ValueError(f"Unsupported view, trim, tracking or speed: {url}")
    rate = Fraction(c["fps"]).limit_denominator(1001)
    if rate not in (Fraction(fps), Fraction(30000, 1001)):
        raise ValueError("Unverified source rate")
    # Studio truncates the native frame count when conforming 29.97 to 30.
    total = int(c["sourceFrames"] * fps / rate)
    c.update(fps=fps, sourceFrames=total, source_total_frames=total)
    return c, digest


def make_clip(base, row, cursor, path):
    fps = base["fps"]
    left, end = round(row.start * fps), round(row.end * fps)
    n = end - left
    if n > fps * 60 or row.end - row.start > 60:
        raise ValueError("Episode exceeds 60 seconds")
    clip = copy.deepcopy(base)
    clip.update(id=s.uid(), name=row.title, importTime=str(time.time_ns() // 1000000))
    s.trim(clip, cursor, left, n)
    clip["deep_track"].update(save_path=str(path.parent / path.parent.name / clip["id"]),
                              cache_path="", original_clip_id="")
    for field in ("maxFadeIn", "maxFadeOut"):
        clip["audio_setting"][field] = min(n // 2, clip["audio_setting"][field])
    nodes = []
    distance, fov = PRESETS[row.mode]
    for key in row.keys:
        frame = left + key.offset_frames
        if frame >= end or (nodes and frame <= nodes[-1]["time"]):
            raise ValueError("Keys must increase within the episode")
        name = s.uid()
        if nodes:
            nodes.append(dict(name=nodes[-1]["name"] + "-" + name, node_type=1,
                              point1X=.5, point1Y=.5, point2X=.5, point2Y=.5, type=1))
        nodes.append(dict(name=name, node_type=0, time=frame, src_time=frame,
                          pan=math.radians(key.pan), tilt=math.radians(key.tilt),
                          roll=math.radians(key.roll), distance=distance, fov=fov,
                          auto_fov=0, is_headtrack=0, state=7))
    clip.update(key_frame_track={"node_list": nodes}, enable_user_keyframe=True)
    return clip


def prepare(project_id, revision, episodes):
    if not 1 <= len(episodes) <= 300 or s.version() != "6.1.2":
        raise ValueError("Expected 1–300 episodes and Studio 6.1.2")
    p, current, path = s.load(project_id)
    index, before = s.read(s.INDEX)
    entries = [e for e in index["projects"] if e["id"] == project_id]
    if (current != revision or len(entries) != 1 or Path(p["projectPath"]) != path.parent
            or any(entries[0][k] != p[k] for k in ("projectPath", "name", "frames", "fps", "aspectRatio"))):
        raise ValueError("Project or registration changed. Refresh inventory.")
    tracks = [t for t in p["tracks"] if t["type"] == 0]
    if (len(tracks) != 1 or tracks[0]["locked"] or p["aspectRatio"] != "16:9"
            or p["fps"] != 30 or p["isPanoramic"] or p.get("autoCutSessionId")):
        raise ValueError("Expected one unlocked standard 16:9 30 fps main track")
    album_path, album_hash, urls = album(path)
    found, mapping, mapping_hash = catalog(path, urls)
    checks = {path: current, s.INDEX: before, album_path: album_hash, mapping: mapping_hash}
    files, bases, additions = {}, {}, []
    cursor = p["frames"]
    used = {(c["url"], c["leftTrim"], c["sourceFrames"] - c["rightTrim"])
            for c in s.videos(p)}
    for row in episodes:
        u = row.source
        if u not in bases:
            if len(found.get(u, [])) != 1:
                raise ValueError(f"Missing or ambiguous album source or footage template: {u}")
            file = media.local(u, {".insv"})
            if str(file) != u:
                raise ValueError("Expected exact local source path")
            files[file] = s.stamp(file)
            sample = found[u][0]
            bases[u], checks[sample] = template(sample, u, p["fps"])
        clip = make_clip(bases[u], row, cursor, path)
        interval = (u, clip["leftTrim"], clip["sourceFrames"] - clip["rightTrim"])
        if interval in used:
            raise ValueError(f"Duplicate interval: {interval}")
        used.add(interval)
        tracks[0]["clips"].append(clip)
        additions.append(dict(clip_id=clip["id"], startFrame=cursor, frameCount=s.duration(clip),
                              source=u, source_in=interval[1], source_out=interval[2], mode=row.mode))
        cursor += s.duration(clip)
    start = p["frames"]
    meta = dict(frames=cursor, lastModifiedTime=datetime.now().strftime("%Y.%m.%d %H:%M:%S"))
    if p["markTrimEnd"] == start and not p.get("markTrimVisible"):
        meta["markTrimEnd"] = cursor
    p.update(meta, modifiedRevision=str(int(p["modifiedRevision"]) + 1))
    entries[0].update(meta)
    summary = dict(project_id=project_id, name=p["name"], fps=p["fps"], offset=start,
                   added_frames=cursor-start, frames=cursor, clips=additions)
    return summary, {path: p, s.INDEX: index}, checks, files


def verify(checks, files):
    s.offline()
    if (any(path.resolve() != path or s.read(path)[1] != digest for path, digest in checks.items())
            or any(path.resolve() != path or s.stamp(path) != stamp for path, stamp in files.items())):
        raise ValueError("Library, template or source changed. Refresh and plan again.")


def publish(plan):
    summary, changes, checks, files = plan
    s.offline()
    with s.INDEX.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(os.fstat(lock.fileno()), s.INDEX.stat()):
            raise ValueError("Library changed")
        verify(checks, files)
        backup = Path(tempfile.mkdtemp(prefix="append-", dir=s.INDEX.parent))
        copies, staged, expected = {}, {}, checks.copy()
        for i, (path, digest) in enumerate(checks.items()):
            copy_path = backup / f"{i}-{path.name}"
            shutil.copyfile(path, copy_path)
            if s.read(copy_path)[1] != digest:
                raise ValueError("Backup verification failed")
            copies[path] = copy_path
        with ExitStack() as stack:
            for path, data in changes.items():
                folder = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=path.parent)))
                temp = folder / path.name
                s.write_json(temp, data)
                os.chmod(temp, path.stat().st_mode & 0o777)
                saved, digest = s.read(temp)
                if saved != data:
                    raise ValueError("Staged verification failed")
                staged[path] = (temp, digest)
            s.write_json(backup / "journal.json", dict(
                plan=summary, files=[dict(path=str(f), backup=b.name, before=checks[f],
                                         after=staged[f][1] if f in staged else None)
                                     for f, b in copies.items()]))
            written = []
            try:
                for path, (temp, digest) in staged.items():
                    verify(expected, files)
                    os.replace(temp, path)
                    written.append(path)
                    expected[path] = digest
                verify(expected, files)
                if any(s.read(f)[0] != data for f, data in changes.items()):
                    raise ValueError("Readback mismatch")
                s.write_json(backup / "verified.json", summary)
            except Exception as exc:
                try:
                    for path in reversed(written):
                        temp = staged[path][0]
                        shutil.copyfile(copies[path], temp)
                        os.chmod(temp, path.stat().st_mode & 0o777)
                        s.offline()
                        if (s.read(path)[1] != expected[path] or s.read(temp)[1] != checks[path]):
                            raise ValueError("Concurrent change")
                        os.replace(temp, path)
                        if s.read(path)[1] != checks[path]:
                            raise ValueError("Rollback mismatch")
                except Exception as recovery:
                    raise RuntimeError(f"Inspect library before retry. Backup: {backup}") from recovery
                raise RuntimeError(f"Append cancelled, originals preserved. Backup: {backup}") from exc
    return dict(**summary, backup=str(backup), verified_on_disk=True,
                revision=expected[next(iter(changes))])
