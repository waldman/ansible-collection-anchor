#
# conftest.py — make this checkout loadable as the collection waldman.anchor
#
import os
import pathlib
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
COLLECTIONS = pathlib.Path(tempfile.mkdtemp())
(COLLECTIONS / "ansible_collections" / "waldman").mkdir(parents=True)
(COLLECTIONS / "ansible_collections" / "waldman" / "anchor").symlink_to(ROOT)

# Ansible reads this when it is first imported.
os.environ["ANSIBLE_COLLECTIONS_PATH"] = str(COLLECTIONS)

from ansible.plugins import loader  # noqa: E402

if hasattr(loader, "init_plugin_loader"):  # ansible-core 2.15+
    loader.init_plugin_loader()
