"""跨文件契约自检：同一份事实有多个副本时，必须一起对。

    python tests/test_contract.py

这个项目里同一件事常常要在两三个地方各写一遍 —— 插件名在代码常量和市场元数据里，
版本号也是，保留天数甚至在三个地方，接口名在注册处和调用处各写一次。

副本不会自己保持同步。分家之后通常也不报错，只是出现「市场显示 v0.1.0、
插件自己说 v0.2.0」这种说不通的现象，或者声明的页面目录根本不存在。

所以这里不测行为，只测**几份副本是不是还是同一个值**。不 import AstrBot。
"""

from __future__ import annotations

import ast
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from astrbot_plugin_usage_stats import store  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
METADATA = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
MAIN_TEXT = (ROOT / "main.py").read_text(encoding="utf-8")
SCHEMA = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
TREE = ast.parse(MAIN_TEXT)
VIEW_JS = (ROOT / "views" / "usage" / "app.js").read_text(encoding="utf-8")


def _constant(name: str):
    """读 main.py 的模块级字符串常量。走语法树，不执行它（那要 AstrBot）。"""
    for node in TREE.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
    raise AssertionError("main.py 里找不到模块级常量 " + name)


def _metadata_scalar(key: str):
    """读 metadata.yaml 的一个顶层标量。为一行数据引 YAML 库不值得。"""
    match = re.search(rf"^{key}:\s*(.+?)\s*$", METADATA, re.M)
    return match.group(1).strip().strip('"') if match else None


VERSION = _constant("VERSION")
PLUGIN_NAME = _constant("PLUGIN_NAME")


def test_version_is_the_same_in_code_and_metadata():
    """插件自己报的版本和市场里显示的必须是同一个。"""
    assert VERSION == _metadata_scalar("version"), (
        f"main.VERSION={VERSION!r}，metadata.yaml={_metadata_scalar('version')!r}"
    )


def test_plugin_name_matches_metadata_and_directory():
    """插件名决定数据目录和 Web 路由，三处必须是同一个。

    AstrBot 用目录名认插件，我们用它算 plugin_data 下的目录，metadata 里还要写一遍
    给市场看。任一处不同，数据就落错地方。
    """
    assert PLUGIN_NAME == _metadata_scalar("name"), (
        f"main.PLUGIN_NAME={PLUGIN_NAME!r}，metadata.yaml={_metadata_scalar('name')!r}"
    )
    assert PLUGIN_NAME == ROOT.name, (
        f"main.PLUGIN_NAME={PLUGIN_NAME!r}，目录名={ROOT.name!r}"
    )


def test_declared_pages_exist():
    """metadata 声明的每个页面，views/ 下都要真的有一份。

    对不上的话，市场里点开就是 404，而且不会有任何日志。
    """
    declared = re.findall(r"^\s*-\s*name:\s*(\S+)\s*$", METADATA, re.M)
    assert declared, "metadata.yaml 里没声明任何 pages"
    for name in declared:
        page = ROOT / "views" / name / "index.html"
        assert page.exists(), f"声明了页面 {name}，但 {page} 不存在"


def test_package_contains_every_runtime_file():
    """打好的包里必须含 views/ 和 .astrbot-plugin/ 下的文件。

    源目录里有、包里没有，装上去就是「WebUI 那一项消失了」——不报错、不提示。
    这个包真的这么发出去过一次：修 bug 重打包时手写了文件清单，漏掉
    views/usage/ 的 index.html、style.css、app.js 三个文件，侧边栏那项直接不见。
    """
    import zipfile

    dist = ROOT / "_dist"
    if not dist.exists():
        dist = ROOT.parent / "_dist"
    zips = sorted(dist.glob("astrbot_plugin_usage_stats-*v" + _metadata_scalar("version") + "*.zip")) if dist.exists() else []
    if not zips:
        return  # 当前版本尚未打包；旧包不代表当前源码的 runtime 清单
    latest = max(zips, key=lambda p: p.stat().st_mtime)
    with zipfile.ZipFile(latest) as archive:
        names = set(archive.namelist())

    required = ["main.py", "event_store.py", "price_catalog.py", "stats.py", "store.py", "patch.py", "attribute.py", "log_tail.py", "views/usage/dashboard.js", "_conf_schema.json", "metadata.yaml", "LICENSE", "THIRD_PARTY_NOTICES.md",
                ".astrbot-plugin/i18n/en-US.json"]
    for name in re.findall(r"^\s*-\s*name:\s*(\S+)\s*$", METADATA, re.M):
        required.append(f"views/{name}/index.html")
        required.append(f"views/{name}/app.js")
        required.append(f"views/{name}/style.css")

    missing = [item for item in required if item not in names]
    assert not missing, f"{latest.name} 里缺 {missing}"


def test_keep_days_default_is_the_same_everywhere():
    """60 这个数写在三个地方：store 的常量、schema 的默认值、_cfg 的默认参数。

    schema 与 _cfg 那一对由 test_config.py 钉；这里补上 store 那份。
    """
    assert store.KEEP_DAYS == SCHEMA["keep_days"]["default"], (
        f"store.KEEP_DAYS={store.KEEP_DAYS}，schema={SCHEMA['keep_days']['default']}"
    )


def test_view_calls_the_route_that_is_registered():
    """后端注册的路由和前端 apiGet 的名字要对得上。

    Bridge 会把 apiGet 打到 /<插件名>/<名字>，所以两边各写一次这个名字 ——
    改了一处没改另一处就是取不到数。
    """
    registered = set()
    for call in ast.walk(TREE):
        if not isinstance(call, ast.Call) or getattr(call.func, "attr", "") != "register_web_api":
            continue
        path, _, methods = call.args[:3]
        if "GET" in ast.literal_eval(methods):
            assert isinstance(path, ast.JoinedStr)
            registered.add(path.values[-1].value.lstrip("/"))
    called = set(re.findall(r'apiGet[(] *"([^"]*)"', VIEW_JS))
    assert called == registered == {"stats", "host_usage", "operations", "insights"}, (called, registered)


def test_verify_doc_cites_real_tests():
    """VERIFY.md 提到的每个用例名，都要真的存在。

    1.3 那张表的全部意义就是「这条已由某个用例覆盖」。引用一个不存在的用例名，
    等于把「没验过」说成「验过了」—— 而这份文档正是给上机的人看的。
    """
    text = (ROOT / "docs" / "archive" / "VERIFY.md").read_text(encoding="utf-8")
    cited = set(re.findall(r"`(test_[a-z_]+)`", text))
    assert cited, "VERIFY.md 里没引用任何用例"
    known: set[str] = set()
    for path in (ROOT / "tests").glob("*.py"):
        known.update(
            re.findall(r"^def (test_[a-z_]+)", path.read_text(encoding="utf-8"), re.M)
        )
    missing = sorted(cited - known)
    assert not missing, f"VERIFY.md 引用了不存在的用例：{missing}"




def _install_manifest():
    tree = ast.parse((ROOT / "tools" / "build_package.py").read_text(encoding="utf-8"))
    return next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "FILES" for target in node.targets))


def test_install_manifest_has_runtime_sources_and_no_development_materials():
    files = _install_manifest()
    required = {"main.py", "host_usage.py", "event_store.py", "price_catalog.py", "patch.py", "stats.py", "store.py", "attribute.py", "log_tail.py",
                "views/usage/index.html", "views/usage/app.js", "views/usage/dashboard.js", "views/usage/style.css", "LICENSE", "THIRD_PARTY_NOTICES.md"}
    html = (ROOT / "views/usage/index.html").read_text(encoding="utf-8")
    required.update("views/usage/" + asset for asset in re.findall(r'(?:src|href)="[.]/([^?"#]+)', html))
    for name in (item for item in files if item.endswith(".py")):
        tree = ast.parse((ROOT / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1:
                modules = [node.module] if node.module else [a.name for a in node.names]
                required.update(mod.replace(".", "/") + ".py" for mod in modules)
    assert required <= set(files), sorted(required - set(files))
    assert len(files) == len(set(files))
    forbidden = {"requirements-dev.txt", "pytest.ini", "ruff.toml", "docs/DEVELOPMENT.md"}
    assert not forbidden.intersection(files)
    assert not any(name.startswith(("tests/", "tools/", "docs/archive/")) for name in files)
    assert all((ROOT / name).is_file() for name in files)


def test_install_manifest_local_document_links_resolve_inside_the_archive():
    import posixpath
    from urllib.parse import unquote
    files = set(_install_manifest())
    for name in files:
        if not name.endswith(".md"):
            continue
        text = (ROOT / name).read_text(encoding="utf-8")
        for target in re.findall(r"\]\(<?([^)>]+)>?\)", text):
            if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:", target) or target.startswith("#"):
                continue
            destination = unquote(target.split("#", 1)[0])
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(name), destination))
            assert resolved in files, f"installation document {name} links to excluded file {resolved}"


def main() -> None:
    cases = [
        test_version_is_the_same_in_code_and_metadata,
        test_plugin_name_matches_metadata_and_directory,
        test_declared_pages_exist,
        test_package_contains_every_runtime_file,
        test_keep_days_default_is_the_same_everywhere,
        test_view_calls_the_route_that_is_registered,
        test_verify_doc_cites_real_tests,
        test_install_manifest_has_runtime_sources_and_no_development_materials,
        test_install_manifest_local_document_links_resolve_inside_the_archive,
    ]
    for case in cases:
        case()
        print(f"  ok  {case.__name__}")
    print(f"{len(cases)} 组用例全部通过")


if __name__ == "__main__":
    main()
