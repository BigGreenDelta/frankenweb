import frankenweb


def test_version_is_semver():
    assert frankenweb.__version__.count(".") == 2
