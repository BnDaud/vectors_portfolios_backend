"""Sign in with Vectored Matrix: real token checks (signed with a test key), and that a
Vectored Matrix account is only ever tied to a portfolio account after both sides are proven."""
import time
from unittest import mock

import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase
from rest_framework.throttling import ScopedRateThrottle

from . import vmatrix_auth
from .models import Profile

API = "/api_root"
VM = "https://vmtest.supabase.co"
STRONG = "Correct-Horse-Battery-9"
KEY = ec.generate_private_key(ec.SECP256R1())
OTHER_KEY = ec.generate_private_key(ec.SECP256R1())


def vm_token(sub="vm-user-1", *, key=KEY, iss=f"{VM}/auth/v1", aud="authenticated", exp_in=3600, email="", meta=None, provider="email"):
    claims = {
        "sub": sub, "iss": iss, "aud": aud, "exp": int(time.time()) + exp_in, "iat": int(time.time()),
        "email": email, "user_metadata": meta or {}, "app_metadata": {"provider": provider, "providers": [provider]},
    }
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": "test"})


def account(username, *, google_sub=None, email="", password=STRONG):
    user = User.objects.create_user(username, password=password, email=email, first_name=username.title())
    if password is None:
        user.set_unusable_password()
        user.save()
    return Profile.objects.create(user=user, display_pic="https://img.example.com/p.png", max_portfolios=1, google_sub=google_sub)


@override_settings(
    SITE_OWNER_USERNAME="owner", VM_SUPABASE_URL=VM, GOOGLE_CLIENT_ID="test-client.apps.googleusercontent.com",
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class VMSignInTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient(HTTP_HOST="localhost")
        roomy = mock.patch.dict(ScopedRateThrottle.THROTTLE_RATES, {"signup": "1000/hour", "login": "1000/min"})
        roomy.start()
        self.addCleanup(roomy.stop)
        # Supabase's published key is our test key (the real client would fetch it over the network).
        jwks = mock.patch.object(vmatrix_auth, "_jwks_client")
        self.jwks = jwks.start()
        self.jwks.return_value.get_signing_key_from_jwt.return_value = mock.Mock(key=KEY.public_key())
        self.addCleanup(jwks.stop)

    def post(self, path, **body):
        return self.client.post(f"{API}/auth/vmatrix{path}", body, format="json")

    def me(self):
        return self.client.get(f"{API}/auth/me").json()

    # --- the token itself -------------------------------------------------------

    def test_only_genuine_current_tokens_from_our_project_are_accepted(self):
        account("ada").__class__.objects.filter(user__username="ada").update(vm_user_id="vm-user-1")
        bad = {
            "other signer": vm_token(key=OTHER_KEY),
            "other project": vm_token(iss="https://evil.supabase.co/auth/v1"),
            "not a user token": vm_token(aud="anon"),
            "expired": vm_token(exp_in=-120),
            "garbage": "not.a.token",
        }
        for why, token in bad.items():
            res = self.post("", access_token=token)
            self.assertEqual(res.status_code, 401, why)
            self.assertNotIn("access_token", res.cookies, why)
        self.assertEqual(self.post("").status_code, 401, "no token at all")
        self.assertEqual(self.post("", access_token=vm_token()).status_code, 200, "the genuine one still works")

    @override_settings(VM_SUPABASE_URL="")
    def test_switched_off_without_the_project_address(self):
        self.assertEqual(self.post("", access_token=vm_token()).status_code, 503)

    # --- signing in -----------------------------------------------------------------

    def test_a_linked_account_signs_in_like_any_login(self):
        profile = account("ada")
        Profile.objects.filter(pk=profile.pk).update(vm_user_id="vm-user-1")
        res = self.post("", access_token=vm_token())
        self.assertEqual(res.json(), {"username": "ada", "linked": "existing"})
        self.assertTrue(res.cookies["access_token"]["httponly"])
        me = self.me()
        self.assertEqual((me["username"], me["vmatrix"]), ("ada", True))

    def test_switched_off_accounts_stay_out(self):
        profile = account("ada")
        Profile.objects.filter(pk=profile.pk).update(vm_user_id="vm-user-1")
        User.objects.filter(username="ada").update(is_active=False)
        res = self.post("", access_token=vm_token())
        self.assertEqual(res.status_code, 403)
        self.assertNotIn("access_token", res.cookies)

    def test_google_verified_email_links_a_google_portfolio_account_automatically(self):
        account("ada", google_sub="g-1", email="Ada@Gmail.com")
        token = vm_token(email="ada@gmail.com", provider="google", meta={"email_verified": True, "full_name": "Ada Lovelace"})
        res = self.post("", access_token=token)
        self.assertEqual(res.json(), {"username": "ada", "linked": "email"})
        self.assertEqual(Profile.objects.get(user__username="ada").vm_user_id, "vm-user-1")

    def test_an_email_alone_never_takes_over_an_account(self):
        # a password account with that email (an address anyone could have typed), or an
        # email Google did not vouch for, or two possible accounts: no automatic link
        account("pwd", email="ada@gmail.com")
        cases = [
            vm_token(email="ada@gmail.com", provider="google", meta={"email_verified": True}),
            vm_token(email="bob@gmail.com", provider="email", meta={"email_verified": True}),
        ]
        account("bob", google_sub="g-2", email="bob@gmail.com")
        for token in cases:
            res = self.post("", access_token=token)
            self.assertTrue(res.json().get("needs_link"), res.json())
            self.assertNotIn("access_token", res.cookies)
        account("twin1", google_sub="g-3", email="twin@gmail.com")
        account("twin2", google_sub="g-4", email="twin@gmail.com")
        res = self.post("", access_token=vm_token(email="twin@gmail.com", provider="google", meta={"email_verified": True}))
        self.assertTrue(res.json().get("needs_link"))
        self.assertFalse(Profile.objects.exclude(vm_user_id=None).exists())

    def test_unlinked_accounts_are_asked_and_offered_a_username(self):
        res = self.post("", access_token=vm_token(meta={"username": "ada_l", "given_name": "Ada", "family_name": "Lovelace"}))
        self.assertEqual(res.json(), {"needs_link": True, "suggested_username": "ada_l", "name": "Ada Lovelace"})
        self.assertFalse(self.me()["authenticated"])

    # --- linking an existing portfolio account ------------------------------------------------

    def test_link_with_the_old_password(self):
        account("ada")
        res = self.post("/link", access_token=vm_token(), username="ada", password="wrong")
        self.assertEqual(res.status_code, 401)
        self.assertIsNone(Profile.objects.get(user__username="ada").vm_user_id)
        res = self.post("/link", access_token=vm_token(), username="ada", password=STRONG)
        self.assertEqual(res.json(), {"username": "ada", "linked": "proved"})
        self.assertEqual(Profile.objects.get(user__username="ada").vm_user_id, "vm-user-1")
        # next time the Vectored Matrix sign-in alone is enough
        self.client.post(f"{API}/auth/logout")
        self.assertEqual(self.post("", access_token=vm_token()).json()["linked"], "existing")

    def test_link_with_the_old_google_sign_in(self):
        account("ada", google_sub="g-1", password=None)
        google = {"iss": "https://accounts.google.com", "sub": "g-1", "email": "a@gmail.com", "email_verified": True}
        with mock.patch("portfolio.auth_views.id_token.verify_oauth2_token", return_value=google):
            res = self.post("/link", access_token=vm_token(), credential="signed.google.token")
        self.assertEqual(res.json()["username"], "ada")
        with mock.patch("portfolio.auth_views.id_token.verify_oauth2_token", return_value={**google, "sub": "g-unknown"}):
            res = self.post("/link", access_token=vm_token("vm-user-2"), credential="signed.google.token")
        self.assertEqual(res.status_code, 404)

    def test_one_to_one_both_ways(self):
        account("ada")
        account("bob")
        self.post("/link", access_token=vm_token(), username="ada", password=STRONG)
        res = self.post("/link", access_token=vm_token(), username="bob", password=STRONG)
        self.assertEqual(res.status_code, 409, "the same Vectored Matrix account can't take a second portfolio account")
        res = self.post("/link", access_token=vm_token("vm-user-2"), username="ada", password=STRONG)
        self.assertEqual(res.status_code, 409, "an already linked portfolio account can't be taken by another")
        self.assertEqual(Profile.objects.get(user__username="ada").vm_user_id, "vm-user-1")
        self.assertIsNone(Profile.objects.get(user__username="bob").vm_user_id)

    def test_link_needs_a_genuine_token_too(self):
        account("ada")
        res = self.post("/link", access_token=vm_token(key=OTHER_KEY), username="ada", password=STRONG)
        self.assertEqual(res.status_code, 401)
        self.assertIsNone(Profile.objects.get(user__username="ada").vm_user_id)

    # --- starting a new portfolio account -------------------------------------------------------

    def test_create_uses_the_vectored_matrix_username_when_free(self):
        token = vm_token(email="ada@gmail.com", provider="google",
                         meta={"username": "ada_l", "full_name": "Ada Lovelace", "avatar_url": "https://lh3.googleusercontent.com/a/x"})
        res = self.post("/create", access_token=token)
        self.assertEqual(res.status_code, 201)
        profile = Profile.objects.select_related("user").get(vm_user_id="vm-user-1")
        user = profile.user
        self.assertEqual((user.username, user.first_name, user.last_name, user.email), ("ada_l", "Ada", "Lovelace", "ada@gmail.com"))
        self.assertEqual((profile.max_portfolios, profile.display_pic, user.has_usable_password()), (1, "https://lh3.googleusercontent.com/a/x", False))
        self.assertEqual(self.post("/create", access_token=token).status_code, 409, "only once")

    def test_create_picks_another_username_when_taken_or_unusable(self):
        account("ada_l")
        res = self.post("/create", access_token=vm_token(meta={"username": "ada_l", "given_name": "Ada"}))
        self.assertNotEqual(res.json()["username"].lower(), "ada_l")
        res = self.post("/create", access_token=vm_token("vm-user-2", meta={"username": "admin", "given_name": "Root"}))
        self.assertTrue(res.json()["username"].startswith("root-"))

    def test_username_only_accounts_keep_no_stand_in_email(self):
        self.post("/create", access_token=vm_token(email="jss1_042@no-email.vectoredmatrix.internal", meta={"username": "jss1_042"}))
        self.assertEqual(User.objects.get(username="jss1_042").email, "")

    # --- connecting while signed in -----------------------------------------------------------

    def test_connect_and_disconnect_while_signed_in(self):
        account("ada")
        self.client.post(f"{API}/auth/login", {"username": "ada", "password": STRONG}, format="json")
        self.assertEqual(self.post("/connect", access_token=vm_token()).json(), {"vmatrix": True})
        self.assertTrue(self.me()["vmatrix"])
        self.assertEqual(self.client.delete(f"{API}/auth/vmatrix/connect").json(), {"vmatrix": False})
        self.assertIsNone(Profile.objects.get(user__username="ada").vm_user_id)

    def test_connect_needs_to_be_signed_in(self):
        account("ada")
        self.assertIn(self.post("/connect", access_token=vm_token()).status_code, (401, 403))
        self.assertIsNone(Profile.objects.get(user__username="ada").vm_user_id)

    def test_cannot_disconnect_the_only_way_in(self):
        self.post("/create", access_token=vm_token(meta={"username": "ada_l"}))
        res = self.client.delete(f"{API}/auth/vmatrix/connect")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Profile.objects.get(user__username="ada_l").vm_user_id, "vm-user-1")

    def test_google_can_be_disconnected_when_vectored_matrix_is_linked(self):
        account("ada", google_sub="g-1", email="ada@gmail.com", password=None)
        self.post("", access_token=vm_token(email="ada@gmail.com", provider="google", meta={"email_verified": True}))
        self.assertEqual(self.client.delete(f"{API}/auth/google/link").json(), {"google": False})
