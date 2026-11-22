"""Sharing with MatLearn: the owner's switches, and that MatLearn's feed sees only what is
switched on, only with its key, never contact details unless allowed, and that views are logged."""
from datetime import date

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from .models import About, MatLearnView, PortfolioTrack, Proficiency, Profile, Resume

API = "/api_root"
STRONG = "Correct-Horse-Battery-9"
KEY = "matlearn-test-key-0123456789"


def person(username, *, vm=None, first="Ada", last="Lovelace"):
    user = User.objects.create_user(username, password=STRONG, first_name=first, last_name=last)
    return Profile.objects.create(user=user, display_pic="https://img.example.com/p.png", max_portfolios=None, vm_user_id=vm)


def portfolio(profile, name, *, skill="Mathematics tutor", location="Lagos", email="me@mail.example", phone="0800", **switches):
    track = PortfolioTrack.objects.create(
        profile=profile, name=name, slug=name.lower().replace(" ", "-"), display_pic="https://img.example.com/t.png",
        location=location, email=email, phone_number=phone,
        **{f"matlearn_{k}": v for k, v in switches.items()},
    )
    about = About.objects.create(track=track, skill=skill, description=f"{name} summary", experience_base_years=4)
    Resume.objects.create(about=about, post="Teacher", company_name="Royal Heights", start_year=date(2020, 1, 1), end_year=date(2024, 1, 1))
    Proficiency.objects.create(about=about, skill_name="Algebra", skill_range=90)
    return track


@override_settings(SITE_OWNER_USERNAME="owner", SITE_URL="https://site.example", MATLEARN_FEED_KEY=KEY,
                   PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SharingSwitchTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient(HTTP_HOST="localhost")

    def sign_in(self, username):
        self.client.post(f"{API}/auth/login", {"username": username, "password": STRONG}, format="json")

    def patch(self, track, **body):
        return self.client.patch(f"{API}/matlearn/sharing/{track.id}", body, format="json")

    def test_needs_sign_in(self):
        track = portfolio(person("ada", vm="vm-1"), "Maths")
        self.assertIn(self.client.get(f"{API}/matlearn/sharing").status_code, (401, 403))
        self.assertIn(self.patch(track, show=True).status_code, (401, 403))

    def test_nothing_is_shared_until_vectored_matrix_is_linked(self):
        track = portfolio(person("ada"), "Maths")
        self.sign_in("ada")
        res = self.patch(track, show=True)
        self.assertEqual(res.status_code, 400)
        self.assertIn("Connect Vectored Matrix", res.json()["detail"])
        self.assertFalse(PortfolioTrack.objects.get(pk=track.pk).matlearn_show)
        self.assertEqual(self.patch(track, show=False).status_code, 200, "switching off is always fine")

    def test_switches_save_and_contact_only_goes_with_the_cv(self):
        track = portfolio(person("ada", vm="vm-1"), "Maths")
        self.sign_in("ada")
        self.assertEqual(self.patch(track, show=True, recruit=True, contact=True).json() | {"views": 0},
                         {"id": track.id, "name": "Maths", "slug": "maths", "show": True, "recruit": True, "contact": True, "views": 0, "last_viewed": None})
        res = self.patch(track, recruit=False)
        self.assertEqual((res.json()["recruit"], res.json()["contact"]), (False, False))
        self.assertEqual(self.patch(track, contact=True).json()["contact"], False, "no contact without the CV")
        self.assertEqual(self.patch(track, show="yes").status_code, 400)
        self.assertEqual(self.patch(track).status_code, 400)

    def test_owners_only_see_and_change_their_own(self):
        mine = portfolio(person("ada", vm="vm-1"), "Maths")
        theirs = portfolio(person("bob", vm="vm-2", first="Bob"), "Physics")
        self.sign_in("ada")
        listed = self.client.get(f"{API}/matlearn/sharing").json()
        self.assertEqual((listed["linked"], [p["id"] for p in listed["portfolios"]]), (True, [mine.id]))
        self.assertEqual(self.patch(theirs, show=True).status_code, 404)
        self.assertFalse(PortfolioTrack.objects.get(pk=theirs.pk).matlearn_show)

    def test_switches_are_not_part_of_the_public_or_editable_portfolio(self):
        track = portfolio(person("ada", vm="vm-1"), "Maths", show=True)
        public = self.client.get(f"{API}/tracks/?username=ada").json()
        self.assertFalse(any(k.startswith("matlearn") for k in public[0]))
        self.sign_in("ada")
        self.client.patch(f"{API}/tracks/{track.id}", {"matlearn_recruit": True}, format="json")
        self.assertFalse(PortfolioTrack.objects.get(pk=track.pk).matlearn_recruit)

    def test_disconnecting_vectored_matrix_turns_sharing_off(self):
        track = portfolio(person("ada", vm="vm-1"), "Maths", show=True, recruit=True, contact=True)
        self.sign_in("ada")
        self.assertEqual(self.client.delete(f"{API}/auth/vmatrix/connect").json(), {"vmatrix": False})
        track.refresh_from_db()
        self.assertEqual((track.matlearn_show, track.matlearn_recruit, track.matlearn_contact), (False, False, False))


@override_settings(SITE_OWNER_USERNAME="owner", SITE_URL="https://site.example", MATLEARN_FEED_KEY=KEY)
class FeedTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient(HTTP_HOST="localhost")

    def feed(self, path, key=KEY, **params):
        headers = {"HTTP_X_MATLEARN_KEY": key} if key is not None else {}
        return self.client.get(f"{API}/matlearn/feed/{path}", params, **headers)

    def test_only_matlearn_with_its_key(self):
        for key in (None, "wrong-key"):
            self.assertEqual(self.feed("recruit", key=key).status_code, 403, key)
            self.assertEqual(self.feed("people/vm-1", key=key).status_code, 403, key)
        with override_settings(MATLEARN_FEED_KEY=""):
            self.assertEqual(self.feed("recruit").status_code, 503, "off without a key")

    def test_a_person_feed_has_only_portfolios_they_chose_to_show(self):
        ada = person("ada", vm="vm-1")
        shown = portfolio(ada, "Maths", show=True)
        portfolio(ada, "Private", recruit=True)
        res = self.feed("people/vm-1").json()
        self.assertEqual(res["has_account"], True)
        self.assertEqual([p["id"] for p in res["portfolios"]], [shown.id])
        item = res["portfolios"][0]
        self.assertEqual((item["url"], item["skill"], item["years_of_experience"]), ("https://site.example/u/ada/maths", "Mathematics tutor", 4))
        self.assertNotIn("email", item)
        self.assertEqual(self.feed("people/vm-unknown").json(), {"has_account": False, "portfolios": []})
        User.objects.filter(username="ada").update(is_active=False)
        self.assertEqual(self.feed("people/vm-1").json()["has_account"], False)

    def test_recruit_search_sees_only_shared_cvs_of_linked_active_accounts(self):
        shared = portfolio(person("ada", vm="vm-1"), "Maths", recruit=True)
        portfolio(person("bob", vm="vm-2", first="Bob"), "Physics", show=True)                  # shown, not for recruiters
        portfolio(person("cy", first="Cy"), "Chem", recruit=True)                              # not linked (can't happen via the API)
        gone = portfolio(person("dee", vm="vm-4", first="Dee"), "Bio", recruit=True)
        User.objects.filter(username="dee").update(is_active=False)
        res = self.feed("recruit").json()
        self.assertEqual((res["total"], [i["id"] for i in res["items"]]), (1, [shared.id]))
        self.assertNotIn("email", res["items"][0])
        self.assertNotIn("phone_number", res["items"][0])
        self.assertNotEqual(gone.id, res["items"][0]["id"])

    def test_recruit_search_and_location_filters_and_pages(self):
        ada = person("ada", vm="vm-1")
        maths = portfolio(ada, "Maths", skill="Mathematics tutor", location="Port Harcourt, Rivers", recruit=True)
        data = portfolio(person("bob", vm="vm-2", first="Bob"), "Data", skill="Data analyst", location="Lagos", recruit=True)
        Proficiency.objects.create(about=data.about, skill_name="SQL", skill_range=80)
        ids = lambda **p: [i["id"] for i in self.feed("recruit", **p).json()["items"]]   # noqa: E731
        self.assertEqual(ids(q="mathematics"), [maths.id])
        self.assertEqual(ids(q="sql"), [data.id], "matches a skill on the CV")
        self.assertEqual(ids(q="algebra", location="rivers"), [maths.id], "both have Algebra; only one is in Rivers")
        self.assertEqual(len(ids(limit=1)), 1)
        self.assertEqual(self.feed("recruit", limit=1, offset=1).json()["total"], 2)
        self.assertEqual(self.feed("recruit", limit="x").status_code, 400)

    def test_a_cv_hides_contact_details_unless_allowed_and_every_view_is_logged(self):
        ada = person("ada", vm="vm-1")
        quiet = portfolio(ada, "Maths", recruit=True)
        open_ = portfolio(ada, "Data", recruit=True, contact=True, email="ada@mail.example", phone="0803")
        cv = self.feed(f"recruit/{quiet.id}", viewer="matlearn_staff").json()
        self.assertEqual((cv["contact_shared"], cv["cv"]["contact"]), (False, ["Lagos"]))
        self.assertEqual(cv["cv"]["experience"][0]["title"], "Teacher")
        self.assertNotIn("me@mail.example", str(cv))
        cv = self.feed(f"recruit/{open_.id}").json()
        self.assertEqual(cv["cv"]["contact"], ["ada@mail.example", "0803", "Lagos"])
        self.assertEqual(list(MatLearnView.objects.filter(track=quiet).values_list("viewer", flat=True)), ["matlearn_staff"])
        # the owner sees it
        client = APIClient(HTTP_HOST="localhost")
        client.force_authenticate(user=ada.user)
        mine = {p["id"]: p for p in client.get(f"{API}/matlearn/sharing").json()["portfolios"]}
        self.assertEqual((mine[quiet.id]["views"], mine[open_.id]["views"]), (1, 1))
        self.assertIsNotNone(mine[quiet.id]["last_viewed"])

    def test_a_cv_that_is_not_shared_is_not_there(self):
        track = portfolio(person("ada", vm="vm-1"), "Maths", show=True)
        self.assertEqual(self.feed(f"recruit/{track.id}").status_code, 404)
        self.assertEqual(self.feed("recruit/999999").status_code, 404)
        self.assertFalse(MatLearnView.objects.exists())
