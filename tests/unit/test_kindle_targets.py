from family_librarian_lab.api import ApiResponse, FamilyLibrarianApi


def _api(listing: ApiResponse):
    calls: list[tuple[str, str, object]] = []

    def request(method, path, *, json_body=None, **_):
        calls.append((method, path, json_body))
        if method == "GET":
            return listing
        if method == "DELETE":
            return ApiResponse(204, None)
        return ApiResponse(200, {"id": "a", "version": 2, "sendByDefault": True})

    api = FamilyLibrarianApi.__new__(FamilyLibrarianApi)
    api._request = request  # type: ignore[method-assign,assignment]
    return api, calls


def _target(identifier: str, address: str):
    return {"id": identifier, "name": identifier, "address": address, "version": 1, "sendByDefault": True}


def test_one_kindle_build_creates_with_put():
    api, calls = _api(ApiResponse(404, None))

    api.set_kindle_address("lab@kindle.test")

    assert api.kindle_targets() == []
    assert calls[1][:2] == ("PUT", "/api/v1/me/delivery/kindle/")
    assert calls[1][2]["expectedVersion"] is None


def test_several_kindle_build_adds_the_first_one():
    api, calls = _api(ApiResponse(200, []))

    api.set_kindle_address("lab@kindle.test")

    assert calls[1][:2] == ("POST", "/api/v1/me/delivery/kindle/")


def test_several_kindle_build_leaves_only_the_requested_address():
    listing = [_target("a", "real@kindle.test"), _target("b", "lab@kindle.test")]
    api, calls = _api(ApiResponse(200, listing))

    api.set_kindle_address("lab@kindle.test")

    assert ("DELETE", "/api/v1/me/delivery/kindle/a?expectedVersion=1", None) in calls
    assert calls[-1][:2] == ("PUT", "/api/v1/me/delivery/kindle/b")
