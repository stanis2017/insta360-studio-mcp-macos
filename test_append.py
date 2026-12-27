import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import append_clips as a
import media
import projects as s
import server


class AppendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        for obj, key, value in [
            (s, "ROOT", root / "TimelineProject"), (s, "INDEX", root / "pro.insproj"),
            (s, "version", lambda: "6.1.2"), (s, "status", lambda: {"running": False}),
            (media, "ROOTS", [root]),
        ]:
            self.enterContext(patch.object(obj, key, value))
        self.addCleanup(server.APPENDS.clear)
        self.folder = s.ROOT / "Trip"
        self.folder.mkdir(parents=True)
        self.pid = s.uid()
        self.path = self.folder / (self.pid + ".insproj")
        self.file = root / "A.insv"
        self.file.write_bytes(b"video")
        u = str(self.file)
        meta = dict(id=self.pid, projectPath=str(self.folder), name="Trip", fps=30,
                    aspectRatio="16:9", frames=10, markTrimEnd=10, isPanoramic=False)
        self.old = dict(type=1, id=s.uid(), url=u, leftTrim=0, rightTrim=990,
                        startFrame=0, sourceFrames=1000)
        self.audio = dict(type=2, clips=[dict(id="music", startFrame=0)])
        s.write_json(self.path, dict(**meta, modifiedRevision="4", tracks=[
            dict(type=0, locked=False, clips=[self.old], transitions=[{"id": "keep"}]),
            self.audio]))
        s.write_json(s.INDEX, dict(projects=[meta, dict(id="other")]))
        s.write_json(self.folder / "project_album_info.data",
                     dict(album_tree=dict(nodes=[dict(type="Footage", media_card_uuid=u)])))
        folder = root / "FootageProject" / "sample"
        folder.mkdir(parents=True)
        item = dict(media_id=u, source_paths=[u], project_dir=str(folder))
        s.write_json(folder.parent / "footage_mapping_index.json",
                     dict(entries=[dict(media_instances=[item])]))
        self.sample = folder / "footage_project.insprj"
        c = dict(url=u, type=1, subtype=1, viewType=0, ratio=8, fps=30000/1001,
                 aspect_ratio_info=dict(current_aspect_ratio=8), sourceFrames=1811,
                 source_total_frames=1811, leftTrim=0, rightTrim=0, source_left_trim=0,
                 source_right_trim=0, deep_track=dict(deep_track_list=[]),
                 head_track=dict(head_track_list=[]), key_frame_track={},
                 camera_movement=dict(camera_movement_models=[]),
                 audio_setting=dict(maxFadeIn=300, maxFadeOut=300, currentVolume=100),
                 stab_setting=dict(enableStab=True))
        s.write_json(self.sample, dict(id=u, projects=[dict(clip=c)]))
        self.row = a.Episode(source=u, start=1, end=3, title="Pass", mode="Ultra",
                             keys=[dict(offset_frames=0, pan=0, tilt=0),
                                   dict(offset_frames=59, pan=-90, tilt=20)])
        self.info = server.list_project_media(self.pid)
        self.original = self.path.read_bytes(), s.INDEX.read_bytes()

    def plan(self, *rows):
        return server.plan_append(self.pid, self.info["revision"], list(rows or [self.row]))

    def commit(self, plan):
        return server.append_clips(plan["plan_id"], self.pid, "Trip")

    def test_commit(self):
        plan = self.plan(self.row, self.row.model_copy(update=dict(start=3, end=5, mode="Dewarp")))
        self.assertEqual(self.original, (self.path.read_bytes(), s.INDEX.read_bytes()))
        result = self.commit(plan)
        self.assertTrue((Path(result["backup"]) / "verified.json").exists())
        p, revision, _ = s.load(self.pid)
        self.assertEqual(result["revision"], revision)
        self.assertEqual(p["frames"], 130)
        self.assertEqual(p["markTrimEnd"], 130)
        self.assertEqual(p["tracks"][1], self.audio)
        track = p["tracks"][0]
        self.assertEqual(track["transitions"], [{"id": "keep"}])
        old, first, last = track["clips"]
        self.assertEqual(old, self.old)
        self.assertEqual((first["sourceFrames"], first["startFrame"], last["startFrame"]), (1812,10,70))
        self.assertEqual(last["audio_setting"]["currentVolume"], 100)
        self.assertTrue(last["stab_setting"]["enableStab"])
        self.assertTrue(s.simple(last, 30))
        left, curve, right = last["key_frame_track"]["node_list"]
        self.assertEqual(curve["name"], left["name"] + "-" + right["name"])
        self.assertEqual((left["time"], right["time"], left["distance"]), (90,149,.4))
        self.assertNotEqual(first["id"], last["id"])
        index = s.read(s.INDEX)[0]["projects"]
        self.assertEqual(index[0]["frames"], 130)
        self.assertEqual(index[1], {"id": "other"})
        with self.assertRaises(ValueError):
            self.commit(plan)
        with self.assertRaises(ValueError):
            server.plan_append(self.pid, revision, [self.row])

    def test_fail_closed(self):
        plan = self.plan()
        for status in (True, None):
            with patch.object(s, "status", return_value={"running": status}), self.assertRaises(RuntimeError):
                self.commit(plan)
        with self.assertRaises(ValueError):
            server.append_clips(plan["plan_id"], self.pid, "Other")
        with patch.object(server.time, "monotonic", return_value=10**15), self.assertRaises(ValueError):
            self.commit(plan)
        self.assertEqual(self.original, (self.path.read_bytes(), s.INDEX.read_bytes()))

    def test_stale(self):
        for file in (self.sample, self.file, s.INDEX, self.path):
            plan = self.plan()
            original = file.read_bytes()
            file.write_bytes(original + b" ")
            with self.assertRaises(ValueError):
                self.commit(plan)
            self.assertEqual(file.read_bytes(), original + b" ")
            file.write_bytes(original)

    def test_ranges(self):
        for changes in [dict(start=3), dict(end=62), dict(end=2), dict(source="/other.insv"),
                        dict(start=59,end=61), dict(keys=self.row.keys[::-1])]:
            with self.assertRaises(ValueError):
                self.plan(self.row.model_copy(update=changes))
        with self.assertRaises(ValueError):
            self.plan(self.row, self.row)

    def test_rollback(self):
        real = os.replace
        def replace(src, dst):
            if dst == s.INDEX:
                raise OSError("index failed")
            real(src, dst)
        with patch.object(os, "replace", replace), self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.commit(self.plan())
        self.assertEqual(self.original, (self.path.read_bytes(), s.INDEX.read_bytes()))

    def test_skill_adapter(self):
        import append_plan
        args = (self.pid, self.info["revision"],
                [dict(**self.row.model_dump(), startFrame=10, frameCount=60, aesthetic=8, event=7)])
        preview = append_plan.run(*args)
        self.assertTrue(preview["dry_run"])
        with self.assertRaises(ValueError):
            append_plan.run(*args, "Trip", "stale")
        result = append_plan.run(*args, "Trip", preview["fingerprint"])
        self.assertTrue(result["verified_on_disk"])
        self.assertEqual(s.videos(s.load(self.pid)[0])[-1]["name"], "01 Pass Э8 С7")
