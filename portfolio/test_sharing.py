"""Sharing with the Vectored Matrix group: the owner's switches, and that each company's feed sees
only what is switched on, only with its own key, never contact details unless allowed, and that
every CV opened is logged with the company that opened it."""
from datetime import date

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from .models import About, PortfolioTrack, Proficiency, Profile, RecruiterView, Resume

API = "/api_root"
STRONG = "Correct-Horse-Battery-9"
MATLEARN_KEY = "matlearn-test-key-0123456789"
VM_KEY = "vectoredmatrix-test-key-98765"
KEYS = {"matlearn": MATLEARN_KEY, "vectoredmatrix": VM_KEY}


def person(username, *, vm=None, first="Ada", last="Lovelace"):
    user = User.objects.create_user(username, password=STRONG, first_name=first, last_name=last)
    return Profile.objects.create(user=user, display_pic="https://img.example.com/p.png", max_portfolios=None, vm_user_id=vm)


def portfolio(profile, name, *, skill="Mathematics tutor", location="Lagos", email="me@mail.example", phone="0800",
              recruit=False, contact=False, show=False):
    track = PortfolioTrack.objects.create(
        profile=profile, name=name, slug=name.lower().replace(" ", "-"), display_pic="https://img.example.com/t.png",
        location=location, email=email, phone_number=phone, vm_recruit=recruit, vm_contact=contact, show_on_matlearn=show,
    )
    about = About.objects.create(track=track, skill=skill, description=f"{name} summary", experience_base_years=4)
    Resume.objects.create(about=about, post="Teacher", company_name="Royal Heights", start_year=date(2020, 1, 1), end_year=date(2024, 1, 1))
    Proficiency.objects.create(about=about, skill_name="Algebra", skill_range=90)
    return track


@override_settings(SITE_OWNER_USERNAME="owner", SITE_URL="https://site.example", FEED_KEYS=KEYS,
                   PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SharingSwitchTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient(HTTP_HOST="localhost")

    def sign_in(self, username):
        self.client.post(f"{API}/auth/login", {"username": username, "password": STRONG}, format="json")

    def patch(self, track, **body):
        return self.client.patch(f"{API}/sharing/{track.id}", body, format="json")

    def test_needs_sign_in(self):
        track = portfolio(person("ada", vm="vm-1"), "Maths")
        self.assertIn(self.client.get(f"{API}/sharing").status_code, (401, 403))
        self.assertIn(self.patch(track, recruit=True).status_code, (401, 403))

    def test_nothing_is_shared_until_vectored_matrix_is_linked(self):
        track = portfolio(person("ada"), "Maths")
        self.sign_in("ada")
        for switch in ("recruit", "show_on_matlearn"):
            res = self.patch(track, **{switch: True})
            self.assertEqual(res.status_code, 400, switch)
            self.assertIn("Connect Vectored Matrix", res.json()["detail"])
        track.refresh_from_db()
        self.assertEqual((track.vm_recruit, track.show_on_matlearn), (False, False))
        self.assertEqual(self.patch(track, recruit=False).status_code, 200, "switching off is always fine")

    def test_switches_save_and_contact_only_goes_with_the_cv(self):
        track = portfolio(person("ada", vm="vm-1"), "Maths")
        self.sign_in("ada")
        res = self.patch(track, recruit=True, contact=True, show_on_matlearn=True).json()
        self.assertEqual(
            res,
            {"id": track.id, "name": "Maths", "slug": "maths", "recruit": True, "contact": True, "show_on_matlearn": True,
             "views": 0, "views_by_company": {}, "last_viewed": None},
        )
        res = self.patch(track, recruit=False).json()
        self.assertEqual((res["recruit"], res["contact"], res["show_on_matlearn"]), (False, False, True))
        self.assertEqual(self.patch(track, contact=True).json()["contact"], False, "no contact without the CV")
        self.assertEqual(self.patch(track, recruit="yes").status_code, 400)
        self.assertEqual(self.patch(track).status_code, 400)

    def test_owners_only_see_and_change_their_own(self):
        mine = portfolio(person("ada", vm="vm-1"), "Maths")
        theirs = portfolio(person("bob", vm="vm-2", first="Bob"), "Physics")
        self.sign_in("ada")
        listed = self.client.get(f"{API}/sharing").json()
        self.assertEqual((listed["linked"], [p["id"] for p in listed["portfolios"]]), (True, [mine.id]))
        self.assertEqual(self.patch(theirs, recruit=True).status_code, 404)
        self.assertFalse(PortfolioTrack.objects.get(pk=theirs.pk).vm_recruit)

    def test_switches_are_not_part_of_the_public_or_editable_portfolio(self):
        track = portfolio(person("ada", vm="vm-1"), "Maths", show=True)
        public = self.client.get(f"{API}/tracks/?username=ada").json()
        self.assertFalse(any(k.startswith(("vm_", "show_on")) for k in public[0]))
        self.sign_in("ada")
        self.client.patch(f"{API}/tracks/{track.id}", {"vm_recruit": True}, format="json")
        self.assertFalse(PortfolioTrack.objects.get(pk=track.pk).vm_recruit)

    def test_disconnecting_vectored_matrix_turns_sharing_off(self):
        track = portfolio(person("ada", vm="vm-1"), "Maths", recruit=True, contact=True, show=True)
        self.sign_in("ada")
        self.assertEqual(self.client.delete(f"{API}/auth/vmatrix/connect").json(), {"vmatrix": False})
        track.refresh_from_db()
        self.assertEqual((track.vm_recruit, track.vm_contact, track.show_on_matlearn), (False, False, False))


@override_settings(SITE_OWNER_USERNAME="owner", SITE_URL="https://site.example", FEED_KEYS=KEYS)
class FeedTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient(HTTP_HOST="localhost")

    def feed(self, path, key=MATLEARN_KEY, **params):
        headers = {"HTTP_X_FEED_KEY": key} if key is not None else {}
        return self.client.get(f"{API}/feed/{path}", params, **headers)

    def test_only_companies_with_their_own_key(self):
        for key in (None, "wrong-key", MATLEARN_KEY + "x"):
            self.assertEqual(self.feed("recruit", key=key).status_code, 403, key)
            self.assertEqual(self.feed("people/vm-1", key=key).status_code, 403, key)
        self.assertEqual(self.feed("recruit", key=VM_KEY).status_code, 200)
        with override_settings(FEED_KEYS={"vectoredmatrix": VM_KEY}):
            self.assertEqual(self.feed("recruit", key=MATLEARN_KEY).status_code, 403, "one company cut off on its own")
            self.assertEqual(self.feed("recruit", key=VM_KEY).status_code, 200)
        with override_settings(FEED_KEYS={}):
            self.assertEqual(self.feed("recruit").status_code, 503, "off without keys")

    def test_a_person_feed_has_only_portfolios_shown_on_that_company(self):
        ada = person("ada", vm="vm-1")
        shown = portfolio(ada, "Maths", show=True)
        portfolio(ada, "Private", recruit=True)
        res = self.feed("people/vm-1").json()
        self.assertEqual((res["has_account"], [p["id"] for p in res["portfolios"]]), (True, [shown.id]))
        item = res["portfolios"][0]
        self.assertEqual((item["url"], item["skill"], item["years_of_experience"]), ("https://site.example/u/ada/maths", "Mathematics tutor", 4))
        self.assertNotIn("email", item)
        self.assertEqual(self.feed("people/vm-1", key=VM_KEY).json(), {"has_account": True, "portfolios": []},
                         "shown on MatLearn is not shown on every company")
        self.assertEqual(self.feed("people/vm-unknown").json(), {"has_account": False, "portfolios": []})
        User.objects.filter(username="ada").update(is_active=False)
        self.assertEqual(self.feed("people/vm-1").json()["has_account"], False)

    def test_recruit_search_sees_only_shared_cvs_of_linked_active_accounts(self):
        shared = portfolio(person("ada", vm="vm-1"), "Maths", recruit=True)
        portfolio(person("bob", vm="vm-2", first="Bob"), "Physics", show=True)          # shown, not for recruiters
        portfolio(person("cy", first="Cy"), "Chem", recruit=True)                      # not linked (can't happen via the API)
        portfolio(person("dee", vm="vm-4", first="Dee"), "Bio", recruit=True)
        User.objects.filter(username="dee").update(is_active=False)
        for key in (MATLEARN_KEY, VM_KEY):
            res = self.feed("recruit", key=key).json()
            self.assertEqual((res["total"], [i["id"] for i in res["items"]]), (1, [shared.id]), key)
            self.assertNotIn("email", res["items"][0])
            self.assertNotIn("phone_number", res["items"][0])

    def test_recruit_search_and_location_filters_and_pages(self):
        maths = portfolio(person("ada", vm="vm-1"), "Maths", skill="Mathematics tutor", location="Port Harcourt, Rivers", recruit=True)
        data = portfolio(person("bob", vm="vm-2", first="Bob"), "Data", skill="Data analyst", location="Lagos", recruit=True)
        Proficiency.objects.create(about=data.about, skill_name="SQL", skill_range=80)
        ids = lambda **p: [i["id"] for i in self.feed("recruit", **p).json()["items"]]   # noqa: E731
        self.assertEqual(ids(q="mathematics"), [maths.id])
        self.assertEqual(ids(q="sql"), [data.id], "matches a skill on the CV")
        self.assertEqual(ids(q="algebra", location="rivers"), [maths.id], "both have Algebra; only one is in Rivers")
        self.assertEqual(len(ids(limit=1)), 1)
        self.assertEqual(self.feed("recruit", limit=1, offset=1).json()["total"], 2)
        self.assertEqual(self.feed("recruit", limit="x").status_code, 400)

    def test_a_cv_hides_contact_unless_allowed_and_every_view_is_logged_by_company(self):
        ada = person("ada", vm="vm-1")
        quiet = portfolio(ada, "Maths", recruit=True)
        open_ = portfolio(ada, "Data", recruit=True, contact=True, email="ada@mail.example", phone="0803")
        cv = self.feed(f"recruit/{quiet.id}", viewer="matlearn_staff").json()
        self.assertEqual((cv["contact_shared"], cv["cv"]["contact"]), (False, ["Lagos"]))
        self.assertEqual(cv["cv"]["experience"][0]["title"], "Teacher")
        self.assertNotIn("me@mail.example", str(cv))
        cv = self.feed(f"recruit/{open_.id}", key=VM_KEY, viewer="vm_hr").json()
        self.assertEqual(cv["cv"]["contact"], ["ada@mail.example", "0803", "Lagos"])
        self.assertEqual(list(RecruiterView.objects.values_list("company", "viewer").order_by("id")),
                         [("matlearn", "matlearn_staff"), ("vectoredmatrix", "vm_hr")])
        client = APIClient(HTTP_HOST="localhost")
        client.force_authenticate(user=ada.user)
        mine = {p["id"]: p for p in client.get(f"{API}/sharing").json()["portfolios"]}
        self.assertEqual((mine[quiet.id]["views_by_company"], mine[open_.id]["views_by_company"]), ({"matlearn": 1}, {"vectoredmatrix": 1}))
        self.assertIsNotNone(mine[quiet.id]["last_viewed"])

    def test_a_cv_that_is_not_shared_is_not_there(self):
        track = portfolio(person("ada", vm="vm-1"), "Maths", show=True)
        self.assertEqual(self.feed(f"recruit/{track.id}").status_code, 404)
        self.assertEqual(self.feed("recruit/999999").status_code, 404)
        self.assertFalse(RecruiterView.objects.exists())
