"""Recursive photo scanning, face detection (YuNet) and face clustering (SFace)."""

import logging
import os
import sqlite3
import threading
from collections.abc import Set
from datetime import datetime

import cv2
import numpy as np

from database import get_db
from paths import resource_dir

log = logging.getLogger(__name__)

MODELS_DIR = os.path.join(resource_dir(), "models")
DETECTOR_MODEL = os.path.join(MODELS_DIR, "face_detection_yunet_2023mar.onnx")
RECOGNIZER_MODEL = os.path.join(MODELS_DIR, "face_recognition_sface_2021dec.onnx")

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}

# Cosine similarity threshold for the live (greedy, mean-linkage) assignment
# used while a run is in progress.
GREEDY_THRESHOLD = 0.32
# Threshold for the final average-linkage re-clustering of all faces. Lower
# than pairwise verification thresholds because it applies to cluster means.
CLUSTER_THRESHOLD = 0.28
# Full re-clustering is O(n^2) memory; above this face count keep greedy results.
MAX_RECLUSTER_FACES = 4000
DETECTION_SCORE_THRESHOLD = 0.8
# A second pass recovers candidates rejected by the conservative first pass.
# Keep this floor well above zero: NMS removes duplicates, not arbitrary false positives.
SECOND_PASS_DETECTION_SCORE_THRESHOLD = 0.55
DETECTION_NMS_IOU_THRESHOLD = 0.4
MAX_DETECTION_SIDE = 1280
MIN_FACE_SIZE = 24
# At most this many embeddings per person are kept in memory for matching.
MAX_EMBEDDINGS_PER_PERSON = 32


# EXIF tags: DateTimeOriginal lives in the Exif sub-IFD, DateTime in IFD0.
EXIF_SUB_IFD = 0x8769
GPS_IFD = 0x8825
TAG_DATETIME_ORIGINAL = 36867
TAG_DATETIME = 306
# GPS IFD tags: latitude/longitude and their N/S, E/W reference.
GPS_LAT_REF, GPS_LAT, GPS_LON_REF, GPS_LON = 1, 2, 3, 4


def _box_iou(a: np.ndarray, b: np.ndarray) -> float:
    """Intersection-over-union for two YuNet (x, y, width, height) boxes."""
    left = max(float(a[0]), float(b[0]))
    top = max(float(a[1]), float(b[1]))
    right = min(float(a[0] + a[2]), float(b[0] + b[2]))
    bottom = min(float(a[1] + a[3]), float(b[1] + b[3]))
    intersection = max(0.0, right - left) * max(0.0, bottom - top)
    area_a = max(0.0, float(a[2])) * max(0.0, float(a[3]))
    area_b = max(0.0, float(b[2])) * max(0.0, float(b[3]))
    union = area_a + area_b - intersection
    return intersection / union if union > 0.0 else 0.0


def _merge_face_detections(
    *batches: np.ndarray | None,
    nms_threshold: float = DETECTION_NMS_IOU_THRESHOLD,
) -> np.ndarray | None:
    """Merge YuNet batches, apply a confidence floor, then confidence-ordered NMS.

    YuNet rows contain 15 values: box, five landmarks, and confidence. NMS is
    deliberately limited to highly overlapping boxes so nearby distinct faces
    are retained. The highest-confidence member of a duplicate group wins.
    """
    present = [
        np.asarray(batch, dtype=np.float32).reshape(-1, 15)
        for batch in batches
        if batch is not None and np.asarray(batch).size
    ]
    if not present:
        return None

    detections = np.concatenate(present, axis=0)
    valid = (
        np.isfinite(detections).all(axis=1)
        & (detections[:, 2] > 0)
        & (detections[:, 3] > 0)
        & (detections[:, 14] >= SECOND_PASS_DETECTION_SCORE_THRESHOLD)
    )
    detections = detections[valid]
    if not len(detections):
        return None

    order = np.argsort(-detections[:, 14], kind="stable")
    kept: list[int] = []
    while len(order):
        current = int(order[0])
        kept.append(current)
        remaining = order[1:]
        order = np.asarray(
            [
                idx for idx in remaining
                if _box_iou(detections[current, :4], detections[int(idx), :4])
                <= nms_threshold
            ],
            dtype=int,
        )
    return detections[kept]


def _detect_faces_with_second_pass(
    detector: cv2.FaceDetectorYN, image: np.ndarray
) -> np.ndarray | None:
    """Run the normal YuNet pass plus a lower-threshold recovery pass.

    The detector's configured production threshold is restored even if the
    second detection call fails.
    """
    detector.setInputSize((image.shape[1], image.shape[0]))
    _, primary = detector.detect(image)
    secondary = None
    try:
        detector.setScoreThreshold(SECOND_PASS_DETECTION_SCORE_THRESHOLD)
        _, secondary = detector.detect(image)
    except Exception as exc:  # noqa: BLE001 - recovery pass is optional
        log.warning(
            "second face-detection pass failed; keeping primary detections: %s",
            exc,
        )
    finally:
        detector.setScoreThreshold(DETECTION_SCORE_THRESHOLD)
    return _merge_face_detections(primary, secondary)


def read_taken_at(path: str) -> float | None:
    """Capture timestamp from EXIF metadata, or None when unavailable."""
    try:
        from PIL import Image

        with Image.open(path) as img:
            exif = img.getexif()
            value = exif.get_ifd(EXIF_SUB_IFD).get(TAG_DATETIME_ORIGINAL) or exif.get(
                TAG_DATETIME
            )
        if not value:
            return None
        return datetime.strptime(str(value).strip(), "%Y:%m:%d %H:%M:%S").timestamp()
    except Exception:  # noqa: BLE001 - EXIF is best-effort
        return None


def _dms_to_degrees(dms, ref) -> float | None:
    """Degrees/minutes/seconds triple plus an N/S/E/W reference to a float."""
    if not dms or not ref:
        return None
    degrees, minutes, seconds = (float(part) for part in dms)
    value = degrees + minutes / 60 + seconds / 3600
    return -value if str(ref).strip().upper() in ("S", "W") else value


def read_gps(path: str) -> tuple[float, float] | None:
    """(latitude, longitude) from EXIF GPS metadata, or None when absent."""
    try:
        from PIL import Image

        with Image.open(path) as img:
            gps = img.getexif().get_ifd(GPS_IFD)
        if not gps:
            return None
        lat = _dms_to_degrees(gps.get(GPS_LAT), gps.get(GPS_LAT_REF))
        lon = _dms_to_degrees(gps.get(GPS_LON), gps.get(GPS_LON_REF))
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        return lat, lon
    except Exception:  # noqa: BLE001 - EXIF is best-effort
        return None


def upsert_photo(
    db: sqlite3.Connection,
    path: str,
    width: int,
    height: int,
    mtime: float,
    existing_id: int | None = None,
) -> int:
    """Insert or refresh a photo row and return its id.

    A changed file keeps its row (and therefore its tags); only its faces are
    dropped so the detector can re-populate them.

    `existing_id` lets a caller that already looked up the row (as
    `_process_photo` does, to check `mtime`) skip a second identical SELECT.
    Left as None, the row is looked up here exactly as before.
    """
    taken_at = read_taken_at(path)
    gps = read_gps(path)
    lat, lon = gps if gps else (None, None)
    if existing_id is None:
        existing = db.execute("SELECT id FROM photos WHERE path = ?", (path,)).fetchone()
        existing_id = existing["id"] if existing is not None else None
    if existing_id is not None:
        photo_id = existing_id
        db.execute("DELETE FROM faces WHERE photo_id = ?", (photo_id,))
        db.execute(
            "UPDATE photos SET filename = ?, width = ?, height = ?, mtime = ?,"
            " taken_at = ?, lat = ?, lon = ? WHERE id = ?",
            (os.path.basename(path), width, height, mtime, taken_at, lat, lon, photo_id),
        )
        return photo_id

    cur = db.execute(
        "INSERT INTO photos (path, filename, width, height, mtime, taken_at, lat, lon)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (path, os.path.basename(path), width, height, mtime, taken_at, lat, lon),
    )
    return cur.lastrowid


def scan_image_files(folder: str) -> list[str]:
    """Return sorted list of image file paths under folder, recursively."""
    files = []
    for root, _dirs, names in os.walk(folder):
        for name in names:
            if os.path.splitext(name)[1].lower() in IMAGE_EXTENSIONS:
                files.append(os.path.join(root, name))
    files.sort()
    return files


def _normalize(vec: np.ndarray) -> np.ndarray:
    norm = np.linalg.norm(vec)
    return vec / norm if norm > 0 else vec


def _average_linkage(embeddings: np.ndarray, threshold: float) -> list[list[int]]:
    """Agglomerative average-linkage clustering on cosine similarities.

    Uses Lance-Williams updates on a full similarity matrix: O(n^2) memory,
    fine for a few thousand faces. Returns a list of index lists.

    Each row keeps a cached best match (``best``/``best_val``) so a merge
    only touches the rows it actually changes, instead of re-copying the
    active submatrix and scanning it from scratch every iteration.
    """
    n = len(embeddings)
    if n == 0:
        return []
    sim = embeddings @ embeddings.T
    np.fill_diagonal(sim, -2.0)
    sizes = np.ones(n)
    members = {i: [i] for i in range(n)}
    active = np.ones(n, dtype=bool)

    best = sim.argmax(axis=1)
    best_val = sim[np.arange(n), best]

    while True:
        i = int(best_val.argmax())
        if best_val[i] < threshold:
            break
        j = int(best[i])

        merged_row = (sizes[i] * sim[i] + sizes[j] * sim[j]) / (sizes[i] + sizes[j])
        sim[i, :] = merged_row
        sim[:, i] = merged_row
        sim[i, i] = -2.0
        sim[j, :] = -2.0
        sim[:, j] = -2.0
        sizes[i] += sizes[j]
        members[i].extend(members.pop(j))
        active[j] = False

        # Row j is gone; row i was rewritten entirely.
        best_val[j] = -2.0
        best[i] = sim[i].argmax()
        best_val[i] = sim[i, best[i]]
        # Rows whose best match was i or j must be rescanned: that column
        # either changed value or disappeared.
        stale = active & ((best == i) | (best == j))
        stale[i] = False
        rows = np.flatnonzero(stale)
        if rows.size:
            cols = sim[rows].argmax(axis=1)
            best[rows] = cols
            best_val[rows] = sim[rows, cols]
        # For every other active row only column i changed; adopt it if better.
        improved = active & (sim[:, i] > best_val)
        improved[i] = False
        best[improved] = i
        best_val[improved] = sim[improved, i]

    return [members[i] for i in np.flatnonzero(active)]


class Analyzer:
    """Runs analysis in a background thread and exposes progress state."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._cancel_event = threading.Event()
        # Cache for _assign_person: person ids plus their stacked mean
        # embeddings, rebuilt whenever a different `persons` dict arrives.
        self._match_source: dict | None = None
        self._match_ids: list[int] = []
        self._match_means: np.ndarray | None = None
        self.progress: dict[str, object] = {
            "status": "idle",  # idle | running | done | canceled | error
            "total": 0,
            "done": 0,
            "current": "",
            "error": "",
        }

    def _set(self, **kwargs: object) -> None:
        with self._lock:
            self.progress.update(kwargs)

    def get_progress(self) -> dict[str, object]:
        with self._lock:
            return dict(self.progress)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, folder: str) -> bool:
        if self.is_running():
            return False
        self._cancel_event.clear()
        self._set(status="running", total=0, done=0, current="", error="")
        self._thread = threading.Thread(target=self._run, args=(folder,), daemon=True)
        self._thread.start()
        return True

    def cancel(self) -> None:
        """Ask a running analysis to stop after the photo it's currently on.

        Whatever was already processed stays committed; faces detected so
        far are kept, just not re-clustered against the rest of the library
        until the next run.
        """
        self._cancel_event.set()

    # ---------------------------------------------------------------- core

    def _run(self, folder: str) -> None:
        try:
            detector = cv2.FaceDetectorYN.create(
                DETECTOR_MODEL, "", (320, 320), DETECTION_SCORE_THRESHOLD
            )
            recognizer = cv2.FaceRecognizerSF.create(RECOGNIZER_MODEL, "")

            files = scan_image_files(folder)
            self._set(total=len(files))

            db = get_db()
            persons = self._load_persons(db)
            # Faces that existed before this run carry assignments from the
            # previous run and any manual edits (rename/merge); they outrank
            # this run's greedy guesses when clusters are mapped to persons.
            confirmed_ids = {r["id"] for r in db.execute("SELECT id FROM faces").fetchall()}

            canceled = False
            processed = 0
            for i, path in enumerate(files):
                if self._cancel_event.is_set():
                    canceled = True
                    break
                self._set(done=i, current=os.path.basename(path))
                try:
                    self._process_photo(db, detector, recognizer, persons, path)
                except Exception as exc:  # noqa: BLE001 - skip unreadable files
                    log.warning("skipping %s: %s", path, exc)
                processed = i + 1

            if not canceled:
                self._set(current="Clustering faces…")
                self._recluster(db, confirmed_ids)
            db.close()
            self._set(
                status="canceled" if canceled else "done",
                done=processed if canceled else len(files),
                current="",
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("analysis of %s failed", folder)
            self._set(status="error", error=str(exc))

    def _load_persons(self, db: sqlite3.Connection) -> dict[int, list[np.ndarray]]:
        """Load stored embeddings grouped by person for incremental clustering."""
        persons: dict[int, list[np.ndarray]] = {}
        rows = db.execute(
            "SELECT person_id, embedding FROM faces WHERE person_id IS NOT NULL"
        ).fetchall()
        for row in rows:
            vec = _normalize(np.frombuffer(row["embedding"], dtype=np.float32))
            persons.setdefault(row["person_id"], []).append(vec)
        for embeddings in persons.values():
            del embeddings[MAX_EMBEDDINGS_PER_PERSON:]
        return persons

    def _process_photo(
        self,
        db: sqlite3.Connection,
        detector: cv2.FaceDetectorYN,
        recognizer: cv2.FaceRecognizerSF,
        persons: dict[int, list[np.ndarray]],
        path: str,
    ) -> None:
        mtime = os.path.getmtime(path)
        existing = db.execute("SELECT id, mtime FROM photos WHERE path = ?", (path,)).fetchone()
        if existing is not None and abs(existing["mtime"] - mtime) < 1e-6:
            return  # already analyzed and unchanged

        image = cv2.imread(path)
        if image is None:
            image = self._read_with_pillow(path)
        if image is None:
            raise ValueError("unreadable image")

        height, width = image.shape[:2]

        # Detect on a downscaled copy for speed, map boxes back to full size.
        scale = 1.0
        detect_img = image
        if max(width, height) > MAX_DETECTION_SIDE:
            scale = MAX_DETECTION_SIDE / max(width, height)
            detect_img = cv2.resize(image, (round(width * scale), round(height * scale)))

        detections = _detect_faces_with_second_pass(detector, detect_img)

        photo_id = upsert_photo(
            db, path, width, height, mtime,
            existing_id=existing["id"] if existing is not None else None,
        )

        if detections is not None:
            for det in detections:
                feature = recognizer.feature(recognizer.alignCrop(detect_img, det))
                embedding = _normalize(feature.flatten().astype(np.float32))

                x, y, w, h = (det[:4] / scale).round().astype(int)
                x, y = max(x, 0), max(y, 0)
                w, h = min(w, width - x), min(h, height - y)
                if w < MIN_FACE_SIZE or h < MIN_FACE_SIZE:
                    continue

                person_id = self._assign_person(db, persons, embedding)
                db.execute(
                    "INSERT INTO faces (photo_id, person_id, x, y, w, h, score, embedding)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (photo_id, person_id, int(x), int(y), int(w), int(h),
                     float(det[14]), embedding.tobytes()),
                )
        db.commit()

    def _match_index(
        self, persons: dict[int, list[np.ndarray]]
    ) -> tuple[list[int], np.ndarray | None]:
        """Person ids and their stacked mean embeddings for `persons`.

        The greedy score of a person is the mean of the face's dot products
        with that person's stored embeddings; the dot product is linear, so
        the score equals the dot product with the person's *mean* embedding.
        Stacking the means turns the per-face scan over every person and
        every stored embedding into one matrix-vector product. The cache is
        keyed on the dict's identity: a run threads one dict through every
        call, and _assign_person keeps the matrix in step with its mutations.
        """
        if self._match_source is not persons:
            self._match_ids = list(persons)
            self._match_means = (
                np.stack([np.stack(v).mean(axis=0) for v in persons.values()])
                if persons
                else None
            )
            self._match_source = persons
        return self._match_ids, self._match_means

    def _assign_person(
        self,
        db: sqlite3.Connection,
        persons: dict[int, list[np.ndarray]],
        embedding: np.ndarray,
    ) -> int:
        """Greedy mean-linkage match against known persons (live preview only).

        The final grouping is decided by _recluster() at the end of the run.
        """
        ids, means = self._match_index(persons)
        best_id, best_sim, best_row = None, -1.0, -1
        if means is not None:
            sims = means @ embedding
            best_row = int(np.argmax(sims))
            best_id, best_sim = ids[best_row], float(sims[best_row])

        if best_id is not None and best_sim >= GREEDY_THRESHOLD:
            stored = persons[best_id]
            if len(stored) < MAX_EMBEDDINGS_PER_PERSON:
                n = len(stored)
                means[best_row] = (means[best_row] * n + embedding) / (n + 1)
                stored.append(embedding)
            return best_id

        person_id = self._create_person(db)
        persons[person_id] = [embedding]
        row = np.array(embedding, dtype=np.float32).reshape(1, -1)
        self._match_means = row if means is None else np.vstack([means, row])
        self._match_ids.append(person_id)
        return person_id

    @staticmethod
    def _create_person(db: sqlite3.Connection) -> int:
        cur = db.execute("INSERT INTO persons (name) VALUES ('')")
        person_id = cur.lastrowid
        db.execute("UPDATE persons SET name = ? WHERE id = ?", (f"Persona {person_id}", person_id))
        return person_id

    # ----------------------------------------------------------- clustering

    def _recluster(
        self, db: sqlite3.Connection, confirmed_ids: Set[int] = frozenset()
    ) -> None:
        """Re-cluster all faces with average-linkage and remap to existing persons.

        Mapping clusters back to persons uses two passes:
        - Confirmed faces (existed before this run, i.e. previous results plus
          manual renames/merges) vote first and MAY map several clusters onto
          one person — that is what keeps a user's manual merge intact.
        - Faces assigned by this run's greedy pass vote second, one-to-one
          only, so a greedy over-merge cannot pull two clusters together.

        Faces the user assigned by hand are pinned: they vote as confirmed and
        are never moved, however the clustering turns out.
        """
        rows = db.execute("SELECT id, person_id, embedding, pinned FROM faces").fetchall()
        if len(rows) < 2 or len(rows) > MAX_RECLUSTER_FACES:
            return

        pinned_ids = {r["id"] for r in rows if r["pinned"]}
        confirmed_ids = set(confirmed_ids) | pinned_ids

        face_ids = [r["id"] for r in rows]
        old_person = [r["person_id"] for r in rows]
        embeddings = np.stack(
            [_normalize(np.frombuffer(r["embedding"], dtype=np.float32)) for r in rows]
        )
        clusters = _average_linkage(embeddings, CLUSTER_THRESHOLD)

        # Per-cluster overlap counts with previous persons, split by whether
        # the vote comes from a confirmed face or a fresh (greedy) one.
        confirmed_overlaps = []  # (count, cluster_index, person_id)
        fresh_overlaps = []
        for ci, members in enumerate(clusters):
            confirmed_counts, fresh_counts = {}, {}
            for m in members:
                pid = old_person[m]
                if pid is None:
                    continue
                bucket = confirmed_counts if face_ids[m] in confirmed_ids else fresh_counts
                bucket[pid] = bucket.get(pid, 0) + 1
            confirmed_overlaps.extend((n, ci, pid) for pid, n in confirmed_counts.items())
            fresh_overlaps.extend((n, ci, pid) for pid, n in fresh_counts.items())

        cluster_person = {}
        used_persons = set()
        for count, ci, pid in sorted(confirmed_overlaps, reverse=True):
            if ci in cluster_person:
                continue
            cluster_person[ci] = pid
            used_persons.add(pid)
        for count, ci, pid in sorted(fresh_overlaps, reverse=True):
            if ci in cluster_person or pid in used_persons:
                continue
            cluster_person[ci] = pid
            used_persons.add(pid)

        for ci, members in enumerate(clusters):
            pid = cluster_person.get(ci)
            if pid is None:
                pid = self._create_person(db)
            db.executemany(
                "UPDATE faces SET person_id = ? WHERE id = ?",
                [(pid, face_ids[m]) for m in members if face_ids[m] not in pinned_ids],
            )

        db.execute(
            "DELETE FROM persons WHERE id NOT IN (SELECT DISTINCT person_id FROM faces"
            " WHERE person_id IS NOT NULL)"
        )
        db.commit()

    @staticmethod
    def _read_with_pillow(path: str) -> np.ndarray | None:
        """Fallback reader for formats cv2.imread cannot open."""
        try:
            from PIL import Image

            with Image.open(path) as img:
                return cv2.cvtColor(np.array(img.convert("RGB")), cv2.COLOR_RGB2BGR)
        except Exception:  # noqa: BLE001
            return None
