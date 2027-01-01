import os
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services.archive_service import create_zip_parts, remove_files


def test_create_zip_parts_preserves_order_and_cleans_temporary_archives():
    with tempfile.TemporaryDirectory() as temp_dir:
        source_path = os.path.join(temp_dir, "source.bin")
        contents = b"abcdefghij"
        with open(source_path, "wb") as source:
            source.write(contents)

        parts = create_zip_parts(source_path, part_size_bytes=4)
        try:
            assert len(parts) == 3
            extracted = []
            for part_path in parts:
                with zipfile.ZipFile(part_path) as archive:
                    payload_name = next(name for name in archive.namelist() if name != "PART.txt")
                    extracted.append(archive.read(payload_name))
            assert b"".join(extracted) == contents
        finally:
            remove_files(parts)

        assert all(not os.path.exists(path) for path in parts)
