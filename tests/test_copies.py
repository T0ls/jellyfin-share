"""Who sees copies, duplicates, suspension and restore, and the log audit (docs/plugin-api.md, "Copies")."""

import logging
import os

import pytest

from app import main

from conftest import ALICE, BOB, owned_by
from test_borrowing import (ALICE_MOVIES, BOB_MOVIES, COPY, FILM, call, client, error, lent, library,  # noqa: F401
                            libraries, ok, save)

CAROL, DAVE = "d" * 32, "e" * 32
CAROL_MOVIES = f"{11:032x}"


@pytest.fixture
def carol(lent, client, tmp_path):
    """Carol views Bob Movies and owns Carol Movies. Alice lends her movies to everyone."""
    service, roots = lent
    fake = service.fake
    fake.users[CAROL] = {"Name": "Carol", "Policy": {"EnabledFolders": [BOB_MOVIES]}}
    folder = tmp_path / "media" / "carol" / "movies"
    folder.mkdir(parents=True)
    fake.add_library("Carol Movies", "movies", [folder], [CAROL], 11)
    service.refresh()
    settings = {ALICE_MOVIES: owned_by(ALICE, lend=True), CAROL_MOVIES: owned_by(CAROL)}
    save(client, settings)
    return service, roots, folder, settings


def phases(service):
    return {(record["recipient"], record["phase"]) for record in service.state["shares"]}


def row(body, user_id):
    return next(entry for entry in body["recipients"] if entry["id"] == user_id)


# --- Viewers -----------------------------------------------------------------------------------

def test_viewers_see_borrows_but_cannot_remove_them(lent, client):
    service, roots = lent
    service.fake.users[CAROL] = {"Name": "Carol", "Policy": {"EnabledFolders": [BOB_MOVIES]}}
    service.refresh()
    body = save(client, {ALICE_MOVIES: owned_by(ALICE, lend=True)})
    # Carol views Bob's library, which does not stop Bob from borrowing. Carol owns no library, so she cannot.
    assert library(body, ALICE_MOVIES)["lendsTo"] == [{"id": BOB, "name": "Bob"}]
    reasons = {entry["id"]: entry["reason"] for entry in library(body, ALICE_MOVIES)["borrowers"]}
    assert reasons[CAROL] == "no_receiving_library"
    assert ok(call(client, "GET", "/catalog", user=CAROL)) == {"libraries": []}
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    body = ok(call(client, "GET", f"/received/{COPY}", user=CAROL))
    assert body["by"] == {"id": BOB, "name": "Bob"} and body["canReturn"] is False
    error(call(client, "DELETE", f"/received/{COPY}", user=CAROL), 403, "not_owner")
    assert (roots["bob"]["movies"] / "Film").exists()


def test_co_owners_can_remove_copies_in_their_library(lent, client):
    service, roots = lent
    service.fake.users[CAROL] = {"Name": "Carol", "Policy": {"EnabledFolders": [BOB_MOVIES]}}
    service.refresh()
    save(client, {ALICE_MOVIES: owned_by(ALICE, lend=True), BOB_MOVIES: owned_by(BOB, owners=[BOB, CAROL])})
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    assert ok(call(client, "GET", f"/received/{COPY}", user=CAROL))["canReturn"] is True
    ok(call(client, "DELETE", f"/received/{COPY}", user=CAROL))
    assert service.state["shares"] == [] and not (roots["bob"]["movies"] / "Film").exists()


# --- Duplicates --------------------------------------------------------------------------------

def test_nobody_gets_an_item_they_already_see(carol, client):
    service, roots, folder, _ = carol
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    item = ok(call(client, "GET", f"/catalog/{ALICE_MOVIES}", user=CAROL))["items"][0]
    assert item["id"] == FILM and item["received"] and item["borrowed"]
    assert item["via"] == {"id": BOB, "name": "Bob"} and item["canReturn"] is False
    error(call(client, "PUT", f"/borrows/{FILM}", user=CAROL), 409, "already_visible")
    error(call(client, "PUT", f"/items/{FILM}/shares/{CAROL}", user=ALICE), 409, "already_visible")
    carol_row = row(ok(call(client, "GET", f"/items/{FILM}", user=ALICE)), CAROL)
    assert carol_row["shared"] is False and carol_row["via"] == {"id": BOB, "name": "Bob"}
    assert not (folder / "Film").exists() and len(service.state["shares"]) == 1
    # Returning from the catalog: Carol sees Bob's copy but may not remove it.
    error(call(client, "DELETE", f"/borrows/{FILM}", user=CAROL), 403, "not_owner")


def test_a_new_copy_suspends_one_nobody_needs_and_restores_it_later(carol, client):
    service, roots, folder, _ = carol
    ok(call(client, "PUT", f"/borrows/{FILM}", user=CAROL))
    assert (folder / "Film" / "Film.mkv").exists()
    # Bob borrows the same film. Carol sees his copy, and she is the only one who opens her library.
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    assert phases(service) == {(CAROL, "suspended"), (BOB, "active")}
    assert not os.path.lexists(folder / "Film")
    carol_row = row(ok(call(client, "GET", f"/items/{FILM}", user=ALICE)), CAROL)
    assert carol_row["shared"] and carol_row["suspended"] and carol_row["via"] == {"id": BOB, "name": "Bob"}
    item = ok(call(client, "GET", f"/catalog/{ALICE_MOVIES}", user=CAROL))["items"][0]
    assert item["via"] == {"id": BOB, "name": "Bob"}
    # Bob returns it: Carol's copy comes back.
    ok(call(client, "DELETE", f"/borrows/{FILM}"))
    assert phases(service) == {(CAROL, "active")}
    assert (folder / "Film" / "Film.mkv").exists()
    item = ok(call(client, "GET", f"/catalog/{ALICE_MOVIES}", user=CAROL))["items"][0]
    assert item["via"] is None and item["canReturn"] is True


def test_shares_suspend_and_restore_like_borrows(carol, client):
    service, roots, folder, _ = carol
    ok(call(client, "PUT", f"/items/{FILM}/shares/{CAROL}", user=ALICE))
    ok(call(client, "PUT", f"/items/{FILM}/shares/{BOB}", user=ALICE))
    assert phases(service) == {(CAROL, "suspended"), (BOB, "active")}
    ok(call(client, "DELETE", f"/items/{FILM}/shares/{BOB}", user=ALICE))
    assert phases(service) == {(CAROL, "active")} and (folder / "Film").exists()


def test_no_suspension_while_another_viewer_needs_the_copy(carol, client):
    service, roots, folder, settings = carol
    # Dave views Carol's library but not Bob's.
    service.fake.users[DAVE] = {"Name": "Dave", "Policy": {"EnabledFolders": [CAROL_MOVIES]}}
    service.refresh()
    ok(call(client, "PUT", f"/borrows/{FILM}", user=CAROL))
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    assert phases(service) == {(CAROL, "active"), (BOB, "active")}
    assert (folder / "Film").exists()


def test_a_suspended_copy_that_is_no_longer_allowed_is_closed(carol, client):
    service, roots, folder, settings = carol
    ok(call(client, "PUT", f"/borrows/{FILM}", user=CAROL))
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    save(client, {**settings, ALICE_MOVIES: owned_by(ALICE, lend=True, lendTo=[BOB])})
    ok(call(client, "DELETE", f"/borrows/{FILM}"))
    assert service.state["shares"] == [] and not os.path.lexists(folder / "Film")


def test_removing_a_suspended_copy_closes_it(carol, client):
    service, roots, folder, _ = carol
    ok(call(client, "PUT", f"/borrows/{FILM}", user=CAROL))
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    body = ok(call(client, "DELETE", f"/items/{FILM}/shares/{CAROL}", user=ALICE))
    assert row(body, CAROL)["shared"] is False and phases(service) == {(BOB, "active")}
    ok(call(client, "DELETE", f"/borrows/{FILM}"))
    assert service.state["shares"] == [] and not os.path.lexists(folder / "Film")


# --- Audit -------------------------------------------------------------------------------------

def test_audit_logs_copies_that_break_the_rules(lent, client, caplog):
    service, roots = lent
    caplog.set_level(logging.WARNING, logger="uvicorn.error")
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    os.symlink(roots["alice"]["movies"] / "Other.mkv", roots["bob"]["movies"] / "Other.mkv")
    # Bob is no longer an owner of his library, and he can now open Alice's.
    service.fake.users[BOB]["Policy"]["EnabledFolders"].append(ALICE_MOVIES)
    service.refresh()
    save(client, {ALICE_MOVIES: owned_by(ALICE, lend=True), BOB_MOVIES: owned_by(BOB, owners=[])})
    assert 'is in "Bob Movies", which Bob does not own' in caplog.text
    assert "Bob sees Film more than once" in caplog.text
    assert f"The symlink {roots['bob']['movies'] / 'Other.mkv'} was not created by the sharing service" in caplog.text


# --- Deleted users (POST /users/{id}/deleted) ----------------------------------------------------

def report_deleted(client, user_id):
    response = call(client, "POST", f"/users/{user_id}/deleted", user=None)
    assert response.status_code == 202, response.text
    assert response.json() == {"accepted": True}


def test_a_deleted_users_copy_nobody_else_sees_is_removed_after_the_next_read(carol, client):
    service, roots, folder, _ = carol
    ok(call(client, "PUT", f"/borrows/{FILM}", user=CAROL))
    assert (folder / "Film").exists()
    del service.fake.users[CAROL]
    report_deleted(client, CAROL)
    service.clean_deleted_users()  # no read since the report: nothing happens yet
    assert (folder / "Film").exists()
    service.refresh()
    service.clean_deleted_users()
    assert not (folder / "Film").exists() and service.state["shares"] == []
    assert (roots["alice"]["movies"] / "Film" / "Film.mkv").exists()


def test_a_deleted_users_copy_others_see_is_kept_and_named(carol, client):
    service, roots, _, _ = carol
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    del service.fake.users[BOB]
    report_deleted(client, BOB.upper())
    service.refresh()
    service.clean_deleted_users()
    assert (roots["bob"]["movies"] / "Film").exists()  # Carol still views Bob Movies
    body = ok(call(client, "GET", f"/items/{FILM}", user=ALICE))
    assert row(body, BOB) | {"viewers": None} == {
        "id": BOB, "name": f"deleted user {BOB}", "deleted": True, "shared": True, "borrowed": True,
        "suspended": False, "kept": None, "via": None, "viewers": None}
    assert row(body, BOB)["viewers"][0] == {"id": BOB, "name": f"deleted user {BOB}", "deleted": True}
    assert "deleted" not in row(body, CAROL)
    # The owner of the original can still remove it.
    ok(call(client, "DELETE", f"/items/{FILM}/shares/{BOB}", user=ALICE))
    assert not (roots["bob"]["movies"] / "Film").exists()


def test_a_reported_deletion_of_an_existing_user_changes_nothing(carol, client, caplog):
    service, _, folder, _ = carol
    ok(call(client, "PUT", f"/borrows/{FILM}", user=CAROL))
    report_deleted(client, CAROL)
    service.refresh()
    service.clean_deleted_users()
    assert CAROL in service.deleted_users  # Jellyfin may still list the user for a moment
    service.deleted_users[CAROL] -= main.DELETION_GRACE
    with caplog.at_level(logging.INFO):
        service.clean_deleted_users()
    assert (folder / "Film").exists() and not service.deleted_users
    assert "still exists" in caplog.text


def test_deleted_user_report_needs_the_token_and_a_valid_id(carol, client):
    error(call(client, "POST", "/users/nope/deleted", user=None), 400, "invalid_request")
    response = client.post(f"/plugin/v2/users/{CAROL}/deleted")
    assert response.status_code == 401


# --- Removed libraries --------------------------------------------------------------------------

@pytest.mark.parametrize("removed, expected", [(BOB_MOVIES, "Nothing was deleted: 1 shares"),
                                               (ALICE_MOVIES, "Nothing was deleted: 0 shares")])
def test_removing_a_library_touches_no_file_and_says_what_is_left(lent, client, caplog, removed, expected):
    service, roots = lent
    ok(call(client, "PUT", f"/borrows/{FILM}"))
    service.fake.folders = [folder for folder in service.fake.folders if folder["ItemId"] != removed]
    with caplog.at_level(logging.WARNING):
        service.refresh()
    assert expected in caplog.text
    copies = 1 if removed == ALICE_MOVIES else 0
    assert f"{copies} copies of its items stay with their recipients" in caplog.text
    assert (roots["bob"]["movies"] / "Film").exists() and len(service.state["shares"]) == 1
