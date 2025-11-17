"""
Production-вариант кластеризации лиц на базе ArcFace + HDBSCAN.
- Детекция и эмбеддинги: InsightFace (ArcFace), app.FaceAnalysis
- Кластеризация: адаптивная плотностная HDBSCAN поверх L2-нормированных эмбеддингов
- Совместим по интерфейсу с упрощённой версией: build_plan_pro, distribute_to_folders, process_group_folder
- Устойчив к Unicode-путям, много-лицам на фото, копированию для мультикластерных кадров

Зависимости:
    pip install insightface onnxruntime opencv-python pillow scikit-learn numpy hdbscan

Автор: prod-ready скелет. Подключайте в своё приложение напрямую.
"""
from __future__ import annotations
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import cv2
from PIL import Image
from collections import defaultdict

try:
    import hdbscan  # type: ignore
except Exception as e:  # pragma: no cover
    hdbscan = None

try:
    from insightface.app import FaceAnalysis
except Exception as e:  # pragma: no cover
    FaceAnalysis = None

IMG_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".tiff", ".webp"}
ProgressCB = Optional[Callable[[str, int], None]]

# ------------------------
# Утилиты ввода/вывода
# ------------------------

def is_image(path: Path) -> bool:
    return path.suffix.lower() in IMG_EXTS


def imread_safe(path: Path) -> Optional[np.ndarray]:
    """Аккуратное чтение изображений (BGR->RGB). Возвращает None при ошибке.
    Используем cv2.imdecode для лучшей поддержки Unicode путей.
    """
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
        img_bgr = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if img_bgr is None:
            return None
        img_rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
        return img_rgb
    except Exception:
        return None


# ------------------------
# Инициализация модели InsightFace
# ------------------------
@dataclass
class ArcFaceConfig:
    det_size: Tuple[int, int] = (640, 640)
    ctx_id: int = 0                   # GPU: индекс, CPU: -1
    allowed_blur: float = 0.8         # порог качества (примерный, отфильтруем явный мусор)


class ArcFaceEmbedder:
    def __init__(self, config: ArcFaceConfig = ArcFaceConfig(), model_name: str = "buffalo_l"):
        if FaceAnalysis is None:
            raise ImportError("insightface не установлен. Установите пакет insightface.")
        self.app = FaceAnalysis(name=model_name)
        # ctx_id=-1 → CPU, иначе GPU. det_size влияет на recall/скорость детектора
        self.app.prepare(ctx_id=config.ctx_id, det_size=config.det_size)
        self.allowed_blur = config.allowed_blur

    def extract(self, img_rgb: np.ndarray) -> List[Dict]:
        """Возвращает список лиц: [{embedding, quality, bbox}]. embedding уже L2-нормирован InsightFace."""
        faces = self.app.get(img_rgb)
        results: List[Dict] = []
        for f in faces:
            # f.normed_embedding — L2-нормированный эмбеддинг (512,)
            emb = getattr(f, "normed_embedding", None)
            if emb is None:
                # запасной путь: normalise raw embedding
                raw = getattr(f, "embedding", None)
                if raw is None:
                    continue
                v = np.asarray(raw, dtype=np.float32)
                n = np.linalg.norm(v) + 1e-12
                emb = (v / n).astype(np.float32)
            else:
                emb = np.asarray(emb, dtype=np.float32)

            # эвристика качества: используем blur/pose/детскую confidence если есть
            quality = float(getattr(f, "det_score", 0.99))
            if quality <= 0:  # страховка
                quality = 0.99

            bbox = tuple(int(x) for x in f.bbox.astype(int).tolist())
            results.append({
                "embedding": emb,
                "quality": quality,
                "bbox": bbox,
            })
        return results


def cluster_embeddings_hdbscan(
    embeddings: np.ndarray,
    min_cluster_size: int = 3,
    min_samples: Optional[int] = None,
) -> np.ndarray:
    """Кластеризация эмбеддингов с адаптивным HDBSCAN."""
    if embeddings.size == 0:
        return np.array([], dtype=np.int32)
    if hdbscan is None:
        raise ImportError("hdbscan не установлен. Установите пакет hdbscan.")

    if embeddings.dtype != np.float32:
        embeddings = embeddings.astype(np.float32)

    norms = np.linalg.norm(embeddings, axis=1, keepdims=True) + 1e-12
    X = embeddings / norms

    clusterer = hdbscan.HDBSCAN(
        metric="euclidean",
        min_cluster_size=min_cluster_size,
        min_samples=min_samples or min_cluster_size,
        cluster_selection_epsilon=0.0,
        cluster_selection_method="eom",
    )
    labels = clusterer.fit_predict(X)

    uniq = sorted(x for x in set(labels.tolist()) if x != -1)
    remap = {old: i for i, old in enumerate(uniq)}
    out = labels.copy()
    for i, lb in enumerate(labels):
        out[i] = remap.get(int(lb), -1)
    return out


# ------------------------
# Основной пайплайн
# ------------------------

def build_global_plan_pro(group_dir: Path, progress_callback: ProgressCB = None,
                         sim_threshold: float = 0.60, min_cluster_size: int = 2,
                         ctx_id: int = 0, det_size: Tuple[int, int] = (640, 640),
                         model_name: str = "buffalo_l") -> Dict:
    """Глобальная кластеризация по всей группе папок для лучшего распознавания одного человека в разных контекстах.

    Собирает все изображения из всех подпапок и кластеризует их одновременно.
    Возвращает план с учетом принадлежности фото к разным папкам.
    """
    t0 = time.time()
    group_dir = Path(group_dir)

    if progress_callback:
        progress_callback(f"🌍 Глобальная кластеризация: {group_dir}", 2)

    # Собираем все изображения из всех подпапок (исключая "общие")
    all_images = []
    subdirs = [d for d in sorted(group_dir.iterdir()) if d.is_dir()]

    for subdir in subdirs:
        if not any(ex in subdir.name.lower() for ex in EXCLUDED_COMMON_NAMES):
            subdir_images = [p for p in subdir.rglob("*") if p.is_file() and is_image(p)]
            all_images.extend(subdir_images)

    if not all_images:
        return {
            "clusters": {},
            "plan": [],
            "unreadable": [],
            "no_faces": [],
        }

    if progress_callback:
        progress_callback(f"📂 Найдено изображений для глобальной кластеризации: {len(all_images)}", 5)

    # Инициализация эмбеддера
    if model_name == "buffalo_l":
        try:
            emb = ArcFaceEmbedder(ArcFaceConfig(det_size=det_size, ctx_id=ctx_id), model_name=model_name)
        except Exception as e:
            print(f"Warning: buffalo_l failed with det_size {det_size}, trying smaller...")
            smaller_det_size = (max(320, det_size[0] // 2), max(320, det_size[1] // 2))
            emb = ArcFaceEmbedder(ArcFaceConfig(det_size=smaller_det_size, ctx_id=ctx_id), model_name=model_name)
            print(f"Using buffalo_l with reduced det_size: {smaller_det_size}")
    else:
        emb = ArcFaceEmbedder(ArcFaceConfig(det_size=det_size, ctx_id=ctx_id), model_name=model_name)

    # Извлекаем эмбеддинги из всех изображений
    owners: List[Path] = []
    all_embeddings: List[np.ndarray] = []
    img_face_count: Dict[Path, int] = {}
    unreadable: List[Path] = []
    no_faces: List[Path] = []

    total = len(all_images)
    for i, img_path in enumerate(all_images):
        if progress_callback and (i % 10 == 0):
            percent = 5 + int((i + 1) / max(1, total) * 50)  # Первые 50% на извлечение
            progress_callback(f"📷 Глобальный анализ {i+1}/{total}", percent)

        img = imread_safe(img_path)
        if img is None:
            unreadable.append(img_path)
            continue

        faces = emb.extract(img)
        if not faces:
            no_faces.append(img_path)
            continue

        img_face_count[img_path] = len(faces)
        for face in faces:
            all_embeddings.append(face["embedding"])
            owners.append(img_path)

    if not all_embeddings:
        return {
            "clusters": {},
            "plan": [],
            "unreadable": [str(p) for p in unreadable],
            "no_faces": [str(p) for p in no_faces],
        }

    X = np.vstack(all_embeddings).astype(np.float32)

    # Глобальная кластеризация
    if progress_callback:
        progress_callback("🔗 Глобальная кластеризация HDBSCAN", 60)

    # Используем более мягкие параметры для глобальной кластеризации
    labels = cluster_embeddings_hdbscan(
        X,
        min_cluster_size=max(2, min_cluster_size),
        min_samples=min_samples,
    )

    if progress_callback:
        progress_callback(f"✅ Глобальная кластеризация завершена: {len(set(labels.tolist()) - {-1})} кластеров", 80)

    # Формирование мапов
    cluster_map: Dict[int, set[Path]] = defaultdict(set)
    cluster_by_img: Dict[Path, set[int]] = defaultdict(set)

    for lb, path in zip(labels, owners):
        if lb == -1:
            continue
        cluster_map[int(lb)].add(path)
        cluster_by_img[path].add(int(lb))

    # План перемещений/копирования для глобальной кластеризации
    plan: List[Dict] = []
    for path in all_images:
        cl = cluster_by_img.get(path)
        if not cl:
            continue

        # Определяем, в какой подпапке находится файл (для корректного распределения)
        subdir_name = None
        for subdir in subdirs:
            try:
                path.relative_to(subdir)
                subdir_name = subdir.name
                break
            except ValueError:
                continue

        plan.append({
            "path": str(path),
            "cluster": sorted(list(cl)),
            "faces": img_face_count.get(path, 0),
            "subdir": subdir_name,  # Добавляем информацию о подпапке
        })

    if progress_callback:
        dt = time.time() - t0
        progress_callback(f"⏱️ Глобальная кластеризация завершена за {dt:.1f}с", 95)

    return {
        "clusters": {str(k): [str(p) for p in sorted(v)] for k, v in cluster_map.items()},
        "plan": plan,
        "unreadable": [str(p) for p in unreadable],
        "no_faces": [str(p) for p in no_faces],
        "global_mode": True,  # Флаг глобальной кластеризации
    }


def build_plan_pro(
    input_dir: Path,
    progress_callback: ProgressCB = None,
    sim_threshold: float = 0.60,
    min_cluster_size: int = 2,
    ctx_id: int = 0,
    det_size: Tuple[int, int] = (640, 640),
    model_name: str = "buffalo_l",
    min_samples: Optional[int] = None,
    joint_mode: str = "copy",
) -> Dict:
    # sim_threshold сохраняем для обратной совместимости — HDBSCAN его не использует.
    """Production-кластеризация лиц с ArcFace + Faiss.

    Возвращает dict:
      {
        "clusters": {"0": ["/abs/path/img1.jpg", ...], ...},
        "plan": [ {"path": str, "cluster": [int, ...], "faces": int}, ...],
        "unreadable": [str, ...],
        "no_faces": [str, ...]
      }
    """
    t0 = time.time()
    input_dir = Path(input_dir)
    if progress_callback:
        progress_callback(f"🚀 Кластеризация: {input_dir}", 2)

    # Инициализация эмбеддера
    # Для buffalo_l используем меньший det_size если память ограничена
    if model_name == "buffalo_l":
        # Пробуем оптимизировать для buffalo_l
        try:
            emb = ArcFaceEmbedder(ArcFaceConfig(det_size=det_size, ctx_id=ctx_id), model_name=model_name)
        except Exception as e:
            print(f"Warning: buffalo_l failed with det_size {det_size}, trying smaller...")
            # Если не получается, пробуем с меньшим размером
            smaller_det_size = (max(320, det_size[0] // 2), max(320, det_size[1] // 2))
            emb = ArcFaceEmbedder(ArcFaceConfig(det_size=smaller_det_size, ctx_id=ctx_id), model_name=model_name)
            print(f"Using buffalo_l with reduced det_size: {smaller_det_size}")
    else:
        emb = ArcFaceEmbedder(ArcFaceConfig(det_size=det_size, ctx_id=ctx_id), model_name=model_name)

    # Сбор изображений
    all_images = [p for p in input_dir.rglob("*") if p.is_file() and is_image(p)]
    if progress_callback:
        progress_callback(f"📂 Найдено изображений: {len(all_images)}", 5)

    owners: List[Path] = []
    all_embeddings: List[np.ndarray] = []
    img_face_count: Dict[Path, int] = {}
    unreadable: List[Path] = []
    no_faces: List[Path] = []

    total = len(all_images)
    for i, img_path in enumerate(all_images):
        if progress_callback and (i % 10 == 0):
            percent = 5 + int((i + 1) / max(1, total) * 60)
            progress_callback(f"📷 Анализ {i+1}/{total}", percent)

        img = imread_safe(img_path)
        if img is None:
            unreadable.append(img_path)
            continue

        faces = emb.extract(img)
        if not faces:
            no_faces.append(img_path)
            continue

        img_face_count[img_path] = len(faces)
        for face in faces:
            all_embeddings.append(face["embedding"])  # уже L2-норм
            owners.append(img_path)

    if not all_embeddings:
        return {
            "clusters": {},
            "plan": [],
            "unreadable": [str(p) for p in unreadable],
            "no_faces": [str(p) for p in no_faces],
        }

    X = np.vstack(all_embeddings).astype(np.float32)

    # Кластеризация через HDBSCAN
    if progress_callback:
        progress_callback("🔗 Кластеризация HDBSCAN", 70)
    labels = cluster_embeddings_hdbscan(
        X,
        min_cluster_size=max(2, min_cluster_size),
        min_samples=min_samples,
    )

    if progress_callback:
        progress_callback(f"✅ Кластеров: {len(set(labels.tolist()) - {-1})}", 85)

    # Формирование мапов
    cluster_map: Dict[int, set[Path]] = defaultdict(set)
    cluster_by_img: Dict[Path, set[int]] = defaultdict(set)

    for lb, path in zip(labels, owners):
        if lb == -1:
            # одиночки: можно поместить в отдельную папку "-1" либо пропустить из плана
            continue
        cluster_map[int(lb)].add(path)
        cluster_by_img[path].add(int(lb))

    # План перемещений/копирования
    plan: List[Dict] = []
    for path in all_images:
        cl = cluster_by_img.get(path)
        if not cl:
            continue
        plan.append({
            "path": str(path),
            "cluster": sorted(list(cl)),
            "faces": img_face_count.get(path, 0),
        })

    if progress_callback:
        dt = time.time() - t0
        progress_callback(f"⏱️ Обработка завершена за {dt:.1f}с", 95)

    return {
        "clusters": {str(k): [str(p) for p in sorted(v)] for k, v in cluster_map.items()},
        "plan": plan,
        "unreadable": [str(p) for p in unreadable],
        "no_faces": [str(p) for p in no_faces],
    }


# ------------------------
# Распределение по папкам (совместимо с упрощённой версией)
# ------------------------

def distribute_to_folders(plan: dict, base_dir: Path, cluster_start: int = 1, progress_callback: ProgressCB = None, common_mode: bool = False, joint_mode: str = "copy", post_validate: bool = False) -> Tuple[int, int, int]:
    import shutil

    moved, copied = 0, 0
    moved_paths = set()

    used_clusters = sorted({c for item in plan.get("plan", []) for c in item["cluster"]})
    # В режиме ОБЩАЯ получаем только кластеры людей с общих фотографий
    common_photo_clusters = set()
    if common_mode:
        # Находим кластеры людей, которые есть на общих фотографиях
        for item in plan.get("plan", []):
            src = Path(item["path"])
            is_common_photo = any(excluded_name in str(src.parent).lower() for excluded_name in EXCLUDED_COMMON_NAMES)
            if is_common_photo:
                common_photo_clusters.update(item["cluster"])

        # Объединяем с used_clusters только кластеры с общих фото
        used_clusters = sorted(set(used_clusters) | common_photo_clusters)

    # В режиме common_mode сохраняем реальные номера кластеров, иначе перенумеровываем
    if common_mode:
        cluster_id_map = {old: old for old in used_clusters}  # Сохраняем реальные номера
    else:
        cluster_id_map = {old: cluster_start + idx for idx, old in enumerate(used_clusters)}

    plan_items = plan.get("plan", [])
    total_items = len(plan_items)
    if progress_callback:
        progress_callback(f"🔄 Распределение {total_items} файлов по папкам...", 0)

    cluster_file_counts: Dict[int, int] = {}
    for item in plan_items:
        src = Path(item["path"])
        # Проверяем, является ли файл общим (находится в папке "общие")
        is_common_photo = any(excluded_name in str(src.parent).lower() for excluded_name in EXCLUDED_COMMON_NAMES)
        
        if not is_common_photo:  # Считаем только НЕ общие фотографии
            clusters = [cluster_id_map[c] for c in item["cluster"]]
            for cid in clusters:
                cluster_file_counts[cid] = cluster_file_counts.get(cid, 0) + 1

    for i, item in enumerate(plan_items):
        if progress_callback:
            percent = int((i + 1) / max(total_items, 1) * 100)
            progress_callback(f"📁 Распределение файлов: {percent}% ({i+1}/{total_items})", percent)

        src = Path(item["path"])  # исходный файл
        clusters = [cluster_id_map[c] for c in item["cluster"]]
        if not src.exists():
            continue
            
        # Проверяем, является ли файл общим (находится в папке "общие")
        is_common_photo = any(excluded_name in str(src.parent).lower() for excluded_name in EXCLUDED_COMMON_NAMES)
        
        if is_common_photo:
            # Общие фотографии копируем в соответствующие папки кластеров в РОДИТЕЛЬСКОЙ директории
            parent_dir = src.parent.parent  # Родительская папка от папки "общие"
            if len(clusters) == 1:
                # Одиночное лицо на общей фотографии
                dst = parent_dir / f"{clusters[0]}" / src.name
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.resolve() != dst.resolve():
                    shutil.copy2(str(src), str(dst))
                    copied += 1
                    print(f"📋 Общая фотография скопирована в кластер {clusters[0]}: {src.name}")
            else:
                # Множественные лица на общей фотографии - копируем во все кластеры
                for cid in clusters:
                    dst = parent_dir / f"{cid}" / src.name
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if src.resolve() != dst.resolve():
                        shutil.copy2(str(src), str(dst))
                        copied += 1
                print(f"📋 Общая фотография с {len(clusters)} лицами скопирована во все кластеры: {src.name}")
            # Общие фото оставляем на месте, не удаляем
            continue

        if len(clusters) == 1:
            # Определяем папку назначения: берем родительскую папку файла
            parent_folder = src.parent
            dst = parent_folder / f"{clusters[0]}" / src.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.resolve() != dst.resolve():
                shutil.move(str(src), str(dst))
                moved += 1
                moved_paths.add(src.parent)
        else:
            # Обработка мульти-кластерных файлов в зависимости от режима
            parent_folder = src.parent
            if joint_mode == "combine":
                # Создаем комбинированную папку
                combo_name = "+".join(str(c) for c in sorted(clusters))
                dst = parent_folder / combo_name / src.name
                dst.parent.mkdir(parents=True, exist_ok=True)
                if src.resolve() != dst.resolve():
                    shutil.move(str(src), str(dst))
                    moved += 1
                    moved_paths.add(src.parent)
            else:  # joint_mode == "copy" (по умолчанию)
                # Копируем в каждую папку кластера
                for cid in clusters:
                    dst = parent_folder / f"{cid}" / src.name
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if src.resolve() != dst.resolve():
                        shutil.copy2(str(src), str(dst))
                        copied += 1
                try:
                    src.unlink()
                except Exception:
                    pass

    # Переименование папок: добавляем количество файлов только для непустых папок
    if progress_callback:
        progress_callback("📝 Переименование папок с количеством файлов...", 95)
    
    # Собираем все уникальные родительские папки из перемещенных файлов
    parent_folders = set()
    for item in plan_items:
        src = Path(item["path"])
        if src.parent.exists():
            parent_folders.add(src.parent)
    
    # Подсчитываем реальное количество файлов в каждой папке в каждой родительской директории
    for parent_folder in parent_folders:
        for cid in cluster_file_counts.keys():
            folder_path = parent_folder / str(cid)
            if folder_path.exists():
                # Считаем реальное количество файлов в папке
                real_count = 0
                for file_path in folder_path.iterdir():
                    if file_path.is_file() and file_path.suffix.lower() in ['.jpg', '.jpeg', '.png', '.bmp', '.tiff']:
                        real_count += 1
                
                if real_count > 0:
                    old_folder = parent_folder / str(cid)
                    new_folder = parent_folder / f"{cid} ({real_count})"
                    try:
                        old_folder.rename(new_folder)
                        print(f"📁 Переименована папка: {old_folder} -> {cid} ({real_count})")
                    except Exception as e:
                        print(f"⚠️ Ошибка переименования папки {cid}: {e}")
                else:
                    # Удаляем пустые папки
                    try:
                        folder_path.rmdir()
                        print(f"🗑️ Удалена пустая папка: {folder_path}")
                    except Exception:
                        pass

    # Чистим пустые каталоги
    if progress_callback:
        progress_callback("🧹 Очистка пустых папок...", 100)
    for p in sorted(moved_paths, key=lambda x: len(str(x)), reverse=True):
        try:
            p.rmdir()
        except Exception:
            pass

    # В режиме ОБЩАЯ создаем пустые папки для всех найденных кластеров + 2 дополнительные
    if common_mode:
        # Создаем папки в родительской папке (не в папке "общие")
        parent_dir = base_dir.parent
        print(f"📁 Создаем папки в родительской директории: {parent_dir}")

        # Создаем папки для всех найденных кластеров (теперь с реальными номерами)
        for cluster_id in used_clusters:
            empty_folder = parent_dir / str(cluster_id)
            empty_folder.mkdir(parents=True, exist_ok=True)
            print(f"📁 Создана пустая папка для кластера: {cluster_id} в {parent_dir}")

        # Создаем 2 дополнительные пустые папки
        max_cluster_id = max(used_clusters) if used_clusters else 0
        for i in range(1, 3):  # Создаем 2 дополнительные папки
            extra_cluster_id = max_cluster_id + i
            extra_folder = parent_dir / str(extra_cluster_id)
            extra_folder.mkdir(parents=True, exist_ok=True)
            print(f"📁 Создана дополнительная пустая папка: {extra_cluster_id} в {parent_dir}")

    # Пост-валидация кластеров
    if post_validate:
        print(f"🔍 [POST-VALIDATE] Начинаем пост-валидацию, post_validate={post_validate}")
        print(f"🔍 [POST-VALIDATE] Количество кластеров для проверки: {len(cluster_file_counts)}")
        if progress_callback:
            progress_callback("🔍 Пост-валидация кластеров...", 95)
        try:
            false_positives_moved = post_validate_clusters(base_dir, cluster_file_counts.keys(), progress_callback)
            print(f"✅ [POST-VALIDATE] Пост-валидация завершена, возвращено {false_positives_moved} фото")
            if false_positives_moved > 0:
                print(f"⚠️ Возвращено {false_positives_moved} фото из false positive кластеров в родительскую папку")
        except Exception as e:
            print(f"❌ [POST-VALIDATE] Критическая ошибка в пост-валидации: {e}")
            import traceback
            traceback.print_exc()

    return moved, copied, cluster_start + len(used_clusters)


# ------------------------
# Пост-валидация кластеров
# ------------------------

def post_validate_clusters(base_dir: Path, cluster_ids: Iterable[int], progress_callback: ProgressCB = None) -> int:
    """Проверяет созданные кластеры на false positives.
    Если в папке кластера оказались лица разных людей, возвращает фото в родительскую папку.

    Возвращает количество перемещенных фото.
    """
    print(f"🔍 [POST-VALIDATE] Функция post_validate_clusters запущена")
    print(f"🔍 [POST-VALIDATE] base_dir: {base_dir}")
    print(f"🔍 [POST-VALIDATE] cluster_ids: {list(cluster_ids)}")

    total_moved = 0
    checked_clusters = 0

    for cluster_id in cluster_ids:
        print(f"🔍 [POST-VALIDATE] Проверяем кластер {cluster_id}")
        cluster_dir = base_dir / str(cluster_id)
        if not cluster_dir.exists():
            continue

        # Собираем все фото из кластерной папки
        cluster_images = []
        for file_path in cluster_dir.iterdir():
            if file_path.is_file() and file_path.suffix.lower() in IMG_EXTS:
                cluster_images.append(file_path)

        print(f"🔍 [POST-VALIDATE] В кластере {cluster_id} найдено {len(cluster_images)} фото: {[p.name for p in cluster_images[:3]]}{'...' if len(cluster_images) > 3 else ''}")

        if len(cluster_images) < 2:
            # Папка с 0-1 фото не проверяем
            print(f"🔍 [POST-VALIDATE] Кластер {cluster_id} пропущен (слишком мало фото)")
            continue

        checked_clusters += 1
        print(f"🔍 [POST-VALIDATE] Начинаем валидацию кластера {cluster_id} с {len(cluster_images)} фото")
        if progress_callback and checked_clusters % 5 == 0:
            progress_callback(f"🔍 Проверено {checked_clusters} кластеров...", 95)

        # Повторно кластеризуем лица из этой папки
        try:
            print(f"🔍 [POST-VALIDATE] Запускаем повторную кластеризацию для кластера {cluster_id}")
            # Создаем временный план только для этой папки
            temp_plan = build_plan_pro(
                cluster_dir,
                progress_callback=None,  # Тихая обработка
                sim_threshold=0.6,
                min_cluster_size=2,
                ctx_id=0,
                det_size=(640, 640),
                joint_mode="copy"
            )

            # Проверяем результат
            clusters_in_folder = temp_plan.get("clusters", {})
            print(f"🔍 [POST-VALIDATE] Результат повторной кластеризации кластера {cluster_id}: {len(clusters_in_folder)} кластеров")
            if len(clusters_in_folder) > 1:
                # False positive! В папке оказались разные люди
                print(f"⚠️ [POST-VALIDATE] False positive в кластере {cluster_id}: найдено {len(clusters_in_folder)} разных людей")
                print(f"⚠️ [POST-VALIDATE] Кластеры в папке: {list(clusters_in_folder.keys())}")

                # Возвращаем все фото обратно в родительскую папку (base_dir)
                for img_path in cluster_images:
                    dst = base_dir / img_path.name
                    counter = 1
                    while dst.exists():
                        stem = img_path.stem
                        suffix = img_path.suffix
                        dst = base_dir / f"{stem}_{counter}{suffix}"
                        counter += 1

                    shutil.move(str(img_path), str(dst))
                    total_moved += 1
                    print(f"↩️ [POST-VALIDATE] Фото {img_path.name} возвращено в {base_dir}")

                # Удаляем пустую папку кластера
                try:
                    cluster_dir.rmdir()
                    print(f"🗑️ [POST-VALIDATE] Удалена false positive папка: {cluster_dir}")
                except Exception as e:
                    print(f"⚠️ [POST-VALIDATE] Не удалось удалить папку {cluster_dir}: {e}")

        except Exception as e:
            print(f"⚠️ [POST-VALIDATE] Ошибка валидации кластера {cluster_id}: {e}")
            import traceback
            traceback.print_exc()
            continue

    if progress_callback:
        progress_callback(f"✅ Пост-валидация завершена: проверено {checked_clusters} кластеров, возвращено {total_moved} фото", 100)

    return total_moved


# ------------------------
# Групповая обработка и «общие» папки
# ------------------------

EXCLUDED_COMMON_NAMES = ["общие", "общая", "common", "shared", "все", "all", "mixed", "смешанные"]


def find_common_folders_recursive(group_dir: Path) -> List[Path]:
    common: List[Path] = []
    print(f"🔍 Ищем общие папки в: {group_dir}")
    for subdir in group_dir.rglob("*"):
        if subdir.is_dir():
            print(f"🔍 Проверяем папку: {subdir.name}")
            if any(ex in subdir.name.lower() for ex in EXCLUDED_COMMON_NAMES):
                print(f"✅ Найдена общая папка: {subdir}")
                common.append(subdir)
    print(f"📁 Найдено общих папок: {len(common)}")
    return common


def process_common_folder_at_level(common_dir: Path, progress_callback: ProgressCB = None,
                                   sim_threshold: float = 0.60, min_cluster_size: int = 2,
                                   ctx_id: int = 0, det_size: Tuple[int, int] = (640, 640)) -> Tuple[int, int]:
    """Обработка «общих» папок: раскладываем лица по подпапкам внутри самой «общей».
    Например: common/ → common/1 (...), common/2 (...)
    Возвращает (moved, copied).
    """
    data = build_plan_pro(common_dir, progress_callback=progress_callback,
                          sim_threshold=sim_threshold, min_cluster_size=min_cluster_size,
                          ctx_id=ctx_id, det_size=det_size)
    moved, copied, _ = distribute_to_folders(data, common_dir, cluster_start=1, progress_callback=progress_callback, common_mode=True)
    return moved, copied


def process_group_folder(group_dir: Path, progress_callback: ProgressCB = None,
                         include_excluded: bool = False, start_cluster_id: int = 1,
                         sim_threshold: float = 0.60, min_cluster_size: int = 2,
                         ctx_id: int = 0, det_size: Tuple[int, int] = (640, 640)) -> Tuple[int, int, int]:
    """Обрабатывает группу подпапок с непрерывной нумерацией кластеров.

    Если include_excluded=False — папки из EXCLUDED_COMMON_NAMES пропускаются.
    Возвращает (moved_total, copied_total, next_cluster_counter).
    """
    group_dir = Path(group_dir)

    if include_excluded:
        commons = find_common_folders_recursive(group_dir)
        for i, c in enumerate(commons):
            if progress_callback:
                progress_callback(f"📋 Общие: {c.name} ({i+1}/{len(commons)})", 5 + int(i / max(1, len(commons)) * 20))
            process_common_folder_at_level(c, progress_callback=progress_callback,
                                           sim_threshold=sim_threshold, min_cluster_size=min_cluster_size,
                                           ctx_id=ctx_id, det_size=det_size)

    subdirs = [d for d in sorted(group_dir.iterdir()) if d.is_dir()]
    if not include_excluded:
        subdirs = [d for d in subdirs if all(ex not in d.name.lower() for ex in EXCLUDED_COMMON_NAMES)]

    total = len(subdirs)
    moved_all, copied_all = 0, 0
    current_cluster_id = start_cluster_id  # Начальный номер кластера

    for i, sub in enumerate(subdirs):
        if progress_callback:
            progress_callback(f"🔍 {sub.name}: кластеризация ({i+1}/{total})", 25 + int(i / max(1, total) * 60))
        data = build_plan_pro(
            input_dir=sub,
            progress_callback=progress_callback,
            sim_threshold=sim_threshold,
            min_cluster_size=min_cluster_size,
            ctx_id=ctx_id,
            det_size=det_size,
        )
        # Передаем текущий номер кластера и получаем следующий
        m, c, next_cluster_id = distribute_to_folders(data, sub, cluster_start=current_cluster_id, progress_callback=progress_callback)
        moved_all += m
        copied_all += c
        current_cluster_id = next_cluster_id  # Обновляем номер для следующей папки

    return moved_all, copied_all, current_cluster_id


def process_group_folder_global(group_dir: Path, progress_callback: ProgressCB = None,
                               include_excluded: bool = False, start_cluster_id: int = 1,
                               sim_threshold: float = 0.60, min_cluster_size: int = 2,
                               ctx_id: int = 0, det_size: Tuple[int, int] = (640, 640),
                               model_name: str = "buffalo_l") -> Tuple[int, int, int]:
    """Обрабатывает группу подпапок с ГЛОБАЛЬНОЙ кластеризацией.

    Все фото из всех подпапок кластеризуются одновременно для лучшего
    распознавания одного человека в разных контекстах.
    """
    group_dir = Path(group_dir)

    if include_excluded:
        commons = find_common_folders_recursive(group_dir)
        for i, c in enumerate(commons):
            if progress_callback:
                progress_callback(f"📋 Общие: {c.name} ({i+1}/{len(commons)})", 5 + int(i / max(1, len(commons)) * 20))
            process_common_folder_at_level(c, progress_callback=progress_callback,
                                           sim_threshold=sim_threshold, min_cluster_size=min_cluster_size,
                                           ctx_id=ctx_id, det_size=det_size)

    # Глобальная кластеризация всех фото сразу
    if progress_callback:
        progress_callback("🌍 Запуск глобальной кластеризации...", 25)

    global_plan = build_global_plan_pro(
        group_dir=group_dir,
        progress_callback=progress_callback,
        sim_threshold=sim_threshold,
        min_cluster_size=min_cluster_size,
        ctx_id=ctx_id,
        det_size=det_size,
        model_name=model_name
    )

    # Распределяем файлы по папкам с учетом глобальной кластеризации
    total_moved, total_copied = 0, 0

    # Группируем план по подпапкам для корректного распределения
    subdirs_plans = defaultdict(list)
    for item in global_plan.get("plan", []):
        subdir = item.get("subdir")
        if subdir:
            subdirs_plans[subdir].append(item)

    # Обрабатываем каждую подпапку отдельно
    subdirs = [d for d in sorted(group_dir.iterdir()) if d.is_dir()]
    current_cluster_id = start_cluster_id

    for subdir in subdirs:
        if any(ex in subdir.name.lower() for ex in EXCLUDED_COMMON_NAMES):
            continue  # Пропускаем общие папки, они уже обработаны

        subdir_plan = {
            "plan": subdirs_plans.get(subdir.name, []),
            "clusters": global_plan.get("clusters", {}),
            "unreadable": [],
            "no_faces": [],
            "global_mode": True
        }

        if progress_callback:
            progress_callback(f"📁 Распределение в папке: {subdir.name}", 75)

        # Распределяем файлы в этой подпапке
        m, c, next_id = distribute_to_folders(subdir_plan, subdir, cluster_start=current_cluster_id,
                                           progress_callback=progress_callback, joint_mode="copy")
        total_moved += m
        total_copied += c
        current_cluster_id = next_id

    return total_moved, total_copied, current_cluster_id


# ------------------------
# CLI-обвязка (опционально)
# ------------------------
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="ArcFace+Faiss face clustering")
    parser.add_argument("input", type=str, help="Папка с изображениями или группа папок")
    parser.add_argument("--group", action="store_true", help="Обрабатывать как группу подпапок")
    parser.add_argument("--global-cluster", action="store_true", help="Использовать глобальную кластеризацию для группы")
    parser.add_argument("--include-common", action="store_true", help="Обрабатывать папки 'общие' внутри группы")
    parser.add_argument("--sim", type=float, default=0.60, help="Порог косинусной близости [0..1]")
    parser.add_argument("--minsz", type=int, default=2, help="Мин. размер кластера")
    parser.add_argument("--cpu", action="store_true", help="Принудительно CPU (ctx_id=-1)")
    parser.add_argument("--det", type=int, nargs=2, default=[640, 640], help="Размер детектора WxH")

    args = parser.parse_args()

    def cb(msg: str, p: int):
        print(f"[{p:3d}%] {msg}")

    if args.group:
        if args.global_cluster:
            moved, copied, _ = process_group_folder_global(
                Path(args.input), progress_callback=cb,
                include_excluded=args.include_common,
                sim_threshold=args.sim, min_cluster_size=args.minsz,
                ctx_id=(-1 if args.cpu else 0), det_size=tuple(args.det),
            )
        else:
            moved, copied, _ = process_group_folder(
                Path(args.input), progress_callback=cb,
                include_excluded=args.include_common,
                sim_threshold=args.sim, min_cluster_size=args.minsz,
                ctx_id=(-1 if args.cpu else 0), det_size=tuple(args.det),
            )
        print(f"DONE: moved={moved}, copied={copied}")
    else:
        data = build_plan_pro(
            Path(args.input), progress_callback=cb,
            sim_threshold=args.sim, min_cluster_size=args.minsz,
            ctx_id=(-1 if args.cpu else 0), det_size=tuple(args.det),
        )
        m, c, _ = distribute_to_folders(data, Path(args.input), cluster_start=1, progress_callback=cb)
        print(f"DONE: moved={m}, copied={c}")
