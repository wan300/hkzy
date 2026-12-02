from backend.access import issue


def enter_workspace(client, subject="管理员", role="admin"):
    client.headers["X-QA-Request"] = "1"
    response = client.post(
        "/api/access/exchange", json={"ticket": issue(subject, role)}
    )
    response.raise_for_status()
