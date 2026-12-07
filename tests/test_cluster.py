import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "cluster/kubernetes/render-elasticsearch.py"
spec = importlib.util.spec_from_file_location("render_elasticsearch", SCRIPT)
render_es = importlib.util.module_from_spec(spec)
spec.loader.exec_module(render_es)
TEMPLATE = render_es.TEMPLATE.read_text()


def test_settings_reach_the_node_count_memory_and_heap():
    text = render_es.render(2, "48Gi", "16g", TEMPLATE)
    assert "      count: 2\n" in text
    assert text.count("memory: 48Gi") == 2  # request and limit
    assert 'value: "-Xms16g -Xmx16g"' in text
    assert "$" not in text


def test_heap_above_31g_is_refused():
    # The JVM would lose compressed object pointers: slower, but no error
    with pytest.raises(ValueError):
        render_es.render(4, "64Gi", "32g", TEMPLATE)
