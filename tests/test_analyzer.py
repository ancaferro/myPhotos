"""Tests for analyzer helpers: file scan, clustering and recluster mapping."""

import numpy as np
import pytest

import analyzer
from analyzer import (
    DETECTION_SCORE_THRESHOLD,
    SECOND_PASS_DETECTION_SCORE_THRESHOLD,
    GREEDY_THRESHOLD,
    MAX_EMBEDDINGS_PER_PERSON,
    Analyzer,
    _average_linkage,
    _detect_faces_with_second_pass,
    _merge_face_detections,
    _normalize,
    scan_image_files,
)


def _unit(dim, axis, noise_seed=None):
    vec = np.zeros(dim, dtype=np.float32)
    vec[axis] = 1.0
    if noise_seed is not None:
        rng = np.random.default_rng(noise_seed)
        vec = vec + rng.normal(0, 0.01, dim).astype(np.float32)
    return vec / np.linalg.norm(vec)


class TestScan:
    def test_recursive_sorted_and_filtered(self, tmp_path):
        (tmp_path / "sub").mkdir()
        for name in ["b.JPG", "a.png", "sub/c.webp", "notes.txt", "d.tiff"]:
            (tmp_path / name).write_bytes(b"x")
        files = scan_image_files(str(tmp_path))
        names = [f.replace(str(tmp_path) + "/", "") for f in files]
        assert names == sorted(["b.JPG", "a.png", "sub/c.webp", "d.tiff"])


class TestNormalize:
    def test_unit_norm(self):
        vec = _normalize(np.array([3.0, 4.0], dtype=np.float32))
        assert abs(np.linalg.norm(vec) - 1.0) < 1e-6

    def test_zero_vector_unchanged(self):
        vec = _normalize(np.zeros(4, dtype=np.float32))
        assert not np.any(vec)


class TestAverageLinkage:
    def test_two_tight_groups(self):
        embeddings = np.stack(
            [_unit(8, 0, s) for s in range(3)] + [_unit(8, 1, s) for s in range(3)]
        )
        clusters = _average_linkage(embeddings, threshold=0.3)
        assert sorted(sorted(c) for c in clusters) == [[0, 1, 2], [3, 4, 5]]

    def test_orthogonal_vectors_stay_separate(self):
        embeddings = np.stack([_unit(4, i) for i in range(4)])
        clusters = _average_linkage(embeddings, threshold=0.3)
        assert len(clusters) == 4

    def test_empty_input(self):
        assert _average_linkage(np.zeros((0, 8), dtype=np.float32), threshold=0.3) == []

    def test_single_face(self):
        assert _average_linkage(_unit(8, 0)[None, :], threshold=0.3) == [[0]]

    def test_matches_naive_average_linkage(self):
        """The cached best-match bookkeeping must give exactly the same
        clusters as recomputing every inter-cluster mean from scratch."""
        rng = np.random.default_rng(7)
        for trial in range(40):
            n = int(rng.integers(2, 30))
            centers = rng.normal(size=(4, 16))
            emb = centers[rng.integers(0, 4, n)] + rng.normal(scale=0.8, size=(n, 16))
            emb = (emb / np.linalg.norm(emb, axis=1, keepdims=True)).astype(np.float32)
            threshold = float(rng.uniform(0.2, 0.9))
            got = sorted(sorted(c) for c in _average_linkage(emb, threshold))
            want = sorted(sorted(c) for c in _naive_average_linkage(emb, threshold))
            assert got == want, (trial, n, threshold)


def _naive_average_linkage(embeddings, threshold):
    """Reference implementation: recompute all inter-cluster means each merge."""
    sim = embeddings @ embeddings.T
    clusters = [[i] for i in range(len(embeddings))]
    while len(clusters) > 1:
        best_score, best_pair = -2.0, None
        for a in range(len(clusters)):
            for b in range(a + 1, len(clusters)):
                score = float(sim[np.ix_(clusters[a], clusters[b])].mean())
                if score > best_score:
                    best_score, best_pair = score, (a, b)
        if best_score < threshold:
            break
        a, b = best_pair
        clusters[a] = clusters[a] + clusters[b]
        del clusters[b]
    return clusters


def _with_similarity(cos):
    """Unit vector whose dot product with the axis-0 unit vector equals cos."""
    vec = np.zeros(8, dtype=np.float32)
    vec[0] = cos
    vec[1] = np.sqrt(1.0 - cos * cos)
    return vec


class TestAssignPerson:
    def test_close_embedding_joins_existing_person(self, db):
        conn = db.get_db()
        a = Analyzer()
        persons = {}
        first = a._assign_person(conn, persons, _unit(8, 0))
        second = a._assign_person(conn, persons, _with_similarity(0.9))
        assert second == first
        assert len(persons[first]) == 2
        conn.close()

    def test_distant_embedding_creates_new_person(self, db):
        conn = db.get_db()
        a = Analyzer()
        persons = {}
        first = a._assign_person(conn, persons, _unit(8, 0))
        second = a._assign_person(conn, persons, _unit(8, 1))
        assert second != first
        assert set(persons) == {first, second}
        names = {r["name"] for r in conn.execute("SELECT name FROM persons")}
        assert names == {f"Persona {first}", f"Persona {second}"}
        conn.close()

    def test_similarity_threshold_boundary(self, db):
        conn = db.get_db()
        a = Analyzer()
        persons = {}
        first = a._assign_person(conn, persons, _unit(8, 0))
        joined = a._assign_person(
            conn, persons, _with_similarity(GREEDY_THRESHOLD + 0.02)
        )
        assert joined == first
        split = a._assign_person(
            conn, {first: [_unit(8, 0)]}, _with_similarity(GREEDY_THRESHOLD - 0.02)
        )
        assert split != first
        conn.close()

    def test_embeddings_per_person_are_capped(self, db, monkeypatch):
        monkeypatch.setattr(analyzer, "MAX_EMBEDDINGS_PER_PERSON", 3)
        conn = db.get_db()
        a = Analyzer()
        persons = {}
        first = a._assign_person(conn, persons, _unit(8, 0))
        for seed in range(1, 6):
            assert a._assign_person(conn, persons, _unit(8, 0, seed)) == first
        assert len(persons[first]) == 3  # capped, membership unchanged
        conn.close()


class TestAssignPersonEquivalence:
    """The matrix matcher must decide exactly like the loop it replaced."""

    @staticmethod
    def _reference(persons, embedding, next_id):
        """The original per-person loop: mean of dot products, first max wins."""
        best_id, best_sim = None, -1.0
        for person_id, embeddings in persons.items():
            sim = float(np.mean([np.dot(embedding, e) for e in embeddings]))
            if sim > best_sim:
                best_id, best_sim = person_id, sim
        if best_id is not None and best_sim >= GREEDY_THRESHOLD:
            if len(persons[best_id]) < MAX_EMBEDDINGS_PER_PERSON:
                persons[best_id].append(embedding)
            return best_id, next_id
        persons[next_id] = [embedding]
        return next_id, next_id + 1

    def test_random_stream_matches_reference(self, db):
        conn = db.get_db()
        rng = np.random.default_rng(42)
        dim = 128
        centers = [
            _normalize(rng.normal(size=dim).astype(np.float32)) for _ in range(6)
        ]
        faces = []
        for i in range(300):
            if i % 3:
                center = centers[rng.integers(len(centers))]
                vec = center + rng.normal(0, 0.08, dim).astype(np.float32)
            else:
                vec = rng.normal(size=dim).astype(np.float32)
            faces.append(_normalize(vec))

        real, real_persons = Analyzer(), {}
        ref_persons, next_ref_id = {}, 1
        ref_of_real = {}
        for face in faces:
            ref_id, next_ref_id = self._reference(ref_persons, face, next_ref_id)
            real_id = real._assign_person(conn, real_persons, face)
            if real_id not in ref_of_real:
                ref_of_real[real_id] = ref_id
            assert ref_of_real[real_id] == ref_id
        assert {ref_of_real[k]: len(v) for k, v in real_persons.items()} == {
            k: len(v) for k, v in ref_persons.items()
        }
        conn.close()


def _seed_faces(db, groups):
    """Insert one photo and faces: groups is a list of (axis, person_id)."""
    conn = db.get_db()
    photo_id = conn.execute(
        "INSERT INTO photos (path, filename, width, height, mtime)"
        " VALUES ('/x.jpg', 'x.jpg', 100, 100, 0)"
    ).lastrowid
    max_person = max(pid for _, pid in groups)
    for pid in range(1, max_person + 1):
        conn.execute("INSERT INTO persons (id, name) VALUES (?, ?)", (pid, f"P{pid}"))
    face_ids = []
    for i, (axis, person_id) in enumerate(groups):
        emb = _unit(8, axis, noise_seed=i)
        face_ids.append(
            conn.execute(
                "INSERT INTO faces (photo_id, person_id, x, y, w, h, score, embedding)"
                " VALUES (?, ?, 0, 0, 30, 30, 0.9, ?)",
                (photo_id, person_id, emb.tobytes()),
            ).lastrowid
        )
    conn.commit()
    return conn, face_ids


class TestRecluster:
    def test_manual_merge_of_two_clusters_is_preserved(self, db):
        # Two distinct embedding groups, all manually assigned to person 1.
        conn, face_ids = _seed_faces(db, [(0, 1), (0, 1), (1, 1), (1, 1)])
        Analyzer()._recluster(conn, confirmed_ids=set(face_ids))
        persons = conn.execute(
            "SELECT DISTINCT person_id FROM faces"
        ).fetchall()
        assert [r["person_id"] for r in persons] == [1]
        conn.close()

    def test_greedy_overmerge_is_split_for_fresh_faces(self, db):
        # Group A confirmed as person 1; group B greedily got person 1 this run.
        conn, face_ids = _seed_faces(db, [(0, 1), (0, 1), (1, 1), (1, 1)])
        Analyzer()._recluster(conn, confirmed_ids=set(face_ids[:2]))
        rows = conn.execute("SELECT id, person_id FROM faces ORDER BY id").fetchall()
        by_face = {r["id"]: r["person_id"] for r in rows}
        assert by_face[face_ids[0]] == by_face[face_ids[1]] == 1
        assert by_face[face_ids[2]] == by_face[face_ids[3]] != 1
        conn.close()

    def test_orphaned_persons_are_deleted(self, db):
        conn, face_ids = _seed_faces(db, [(0, 1), (0, 1), (0, 2)])
        # All three faces form one cluster; person 1 wins the vote 2:1 and
        # person 2 loses its only face.
        Analyzer()._recluster(conn, confirmed_ids=set(face_ids))
        names = [r["name"] for r in conn.execute("SELECT name FROM persons").fetchall()]
        assert names == ["P1"]
        conn.close()

    def test_small_and_large_sets_are_skipped(self, db, monkeypatch):
        conn, face_ids = _seed_faces(db, [(0, 1)])
        Analyzer()._recluster(conn, confirmed_ids=set())  # single face: no-op
        assert conn.execute("SELECT person_id FROM faces").fetchone()[0] == 1
        monkeypatch.setattr(analyzer, "MAX_RECLUSTER_FACES", 0)
        Analyzer()._recluster(conn, confirmed_ids=set())  # over the cap: no-op
        assert conn.execute("SELECT person_id FROM faces").fetchone()[0] == 1
        conn.close()



class _FakeYuNet:
    def __init__(self, batches, fail_on_call=None):
        self.batches = iter(batches)
        self.threshold = DETECTION_SCORE_THRESHOLD
        self.fail_on_call = fail_on_call
        self.calls = 0

    def setInputSize(self, size):
        self.input_size = size

    def setScoreThreshold(self, threshold):
        self.threshold = threshold

    def detect(self, image):
        self.calls += 1
        if self.calls == self.fail_on_call:
            raise RuntimeError("synthetic detector failure")
        return 1, next(self.batches)


def _detection(x, y, width, height, score):
    row = np.zeros(15, dtype=np.float32)
    row[:4] = [x, y, width, height]
    row[14] = score
    return row


class TestSecondPassDetection:
    def test_second_pass_recovers_candidate_and_nms_keeps_best_duplicate(self):
        primary = np.stack([_detection(10, 10, 40, 40, 0.93)])
        secondary = np.stack([
            _detection(11, 11, 40, 40, 0.86),  # duplicate of primary
            _detection(100, 10, 35, 35, 0.61),  # additional lower-score face
        ])
        detector = _FakeYuNet([primary, secondary])

        detections = _detect_faces_with_second_pass(
            detector, np.zeros((160, 240, 3), dtype=np.uint8)
        )

        assert detections is not None
        assert len(detections) == 2
        assert detections[:, 14].tolist() == pytest.approx([0.93, 0.61])
        assert detector.calls == 2
        assert detector.threshold == DETECTION_SCORE_THRESHOLD
        assert detector.input_size == (240, 160)

    def test_confidence_floor_rejects_weak_candidate(self):
        candidates = np.stack([
            _detection(10, 10, 30, 30, 0.54),
            _detection(80, 10, 30, 30, SECOND_PASS_DETECTION_SCORE_THRESHOLD),
        ])

        detections = _merge_face_detections(candidates)

        assert detections is not None
        assert len(detections) == 1
        assert detections[0, 14] == pytest.approx(
            SECOND_PASS_DETECTION_SCORE_THRESHOLD
        )

    def test_second_pass_failure_falls_back_to_primary_detections(self):
        primary = np.stack([
            _detection(10, 10, 30, 30, 0.91),
            _detection(55, 10, 30, 30, 0.84),
        ])
        detector = _FakeYuNet([primary], fail_on_call=2)

        detections = _detect_faces_with_second_pass(
            detector, np.zeros((80, 100, 3), dtype=np.uint8)
        )

        assert detections is not None
        assert len(detections) == 2
        assert detections[:, 14].tolist() == pytest.approx([0.91, 0.84])
        assert detector.calls == 2
        assert detector.threshold == DETECTION_SCORE_THRESHOLD

    def test_non_overlapping_nearby_faces_are_not_suppressed(self):
        candidates = np.stack([
            _detection(10, 10, 30, 30, 0.9),
            _detection(43, 10, 30, 30, 0.7),
        ])

        detections = _merge_face_detections(candidates)

        assert detections is not None
        assert len(detections) == 2
