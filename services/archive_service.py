"""Create ZIP archives containing numbered chunks for messaging-platform uploads."""
import os
import tempfile
import zipfile

from utils.logger import get_logger

logger = get_logger(__name__)


def create_zip_parts(file_path: str, part_size_bytes: int) -> list[str]:
    """Split a file into numbered ZIP files whose payloads fit within the given limit."""
    if part_size_bytes <= 0:
        raise ValueError("Part size must be greater than zero.")
    if not os.path.isfile(file_path):
        raise FileNotFoundError("فایل برای فشرده‌سازی یافت نشد.")

    source_name = os.path.basename(file_path)
    archive_name = "".join(
        char for char in source_name if char.isalnum() or char in "._- "
    ).strip(" .") or "file"
    output_dir = os.path.dirname(os.path.abspath(file_path))
    part_paths: list[str] = []

    try:
        with open(file_path, "rb") as source:
            part_number = 0
            while chunk := source.read(part_size_bytes):
                part_number += 1
                descriptor, part_path = tempfile.mkstemp(
                    prefix="bale-part-", suffix=".zip", dir=output_dir
                )
                os.close(descriptor)
                part_paths.append(part_path)
                member_name = f"{archive_name}.part-{part_number:04d}"
                with zipfile.ZipFile(part_path, "w", compression=zipfile.ZIP_STORED) as archive:
                    archive.writestr(member_name, chunk)
                    archive.writestr(
                        "PART.txt",
                        f"Part {part_number:04d}. Extract each part and combine the payload files in order.\n",
                    )
        if not part_paths:
            raise ValueError("فایل خالی است و پارت ZIP برای آن ساخته نشد.")
        return part_paths
    except Exception:
        remove_files(part_paths)
        raise


def remove_files(file_paths: list[str]) -> None:
    for file_path in file_paths:
        try:
            os.remove(file_path)
        except FileNotFoundError:
            pass
        except OSError as error:
            logger.error(f"[ARCHIVE] Could not remove temporary part {file_path}: {error}")
