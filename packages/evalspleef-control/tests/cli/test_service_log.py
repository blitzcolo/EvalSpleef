from evalspleef.control.cli.service import without_password


def test_the_store_url_in_the_log_carries_no_password() -> None:
    url = "postgresql://evalspleef:s3cret@postgres:5432/evalspleef"
    shown = without_password(url)
    assert "s3cret" not in shown
    assert shown == "postgresql://evalspleef:***@postgres:5432/evalspleef"


def test_urls_without_a_password_are_logged_as_they_are() -> None:
    for url in ("sqlite:////var/lib/evalspleef/store.sqlite3", "postgresql://postgres:5432/db"):
        assert without_password(url) == url
