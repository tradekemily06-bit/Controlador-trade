from security.public_status_cors import public_status_cors_headers


def test_public_status_allows_only_exact_configured_origin():
    headers = public_status_cors_headers(
        {
            "PATH_INFO": "/api/auth/status",
            "HTTP_ORIGIN": "https://app.example.com",
        },
        "https://app.example.com,https://preview.example.com",
    )

    assert ("Access-Control-Allow-Origin", "https://app.example.com") in headers
    assert ("Vary", "Origin") in headers


def test_public_status_rejects_unlisted_origin_and_does_not_enable_credentials():
    headers = public_status_cors_headers(
        {
            "PATH_INFO": "/api/auth/status",
            "HTTP_ORIGIN": "https://attacker.example",
        },
        "https://app.example.com",
    )

    assert ("Vary", "Origin") in headers
    assert not any(name == "Access-Control-Allow-Origin" for name, _ in headers)
    assert not any(name == "Access-Control-Allow-Credentials" for name, _ in headers)


def test_cors_is_not_added_to_authenticated_api_routes():
    headers = public_status_cors_headers(
        {
            "PATH_INFO": "/api/decisions",
            "HTTP_ORIGIN": "https://app.example.com",
        },
        "https://app.example.com",
    )

    assert headers == []
