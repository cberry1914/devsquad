from devsquad.registry import Registry, slugify


def test_slugify():
    assert slugify("My Login App!") == "my-login-app"


def test_create_and_list(tmp_path):
    reg = Registry(tmp_path)
    p = reg.create("Login App", "a login page")
    assert p.name == "login-app"
    assert (tmp_path / "login-app" / "app").is_dir()
    assert [x.name for x in reg.list()] == ["login-app"]
    assert reg.get("missing") is None
