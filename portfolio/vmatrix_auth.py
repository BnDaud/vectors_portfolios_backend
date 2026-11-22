"""
"Sign in with Vectored Matrix": the same account people use on Vectored Matrix and MatLearn
(username + password, or Continue with Google), run by Vectored Matrix's Supabase project.

The browser signs in with Supabase itself and sends the resulting access token here. This file
checks the token (Supabase's published keys, audience, issuer, expiry) and then signs the person
in to this site exactly like any other login: the usual httpOnly cookies, so nothing else changes.

Which portfolio account a Vectored Matrix account belongs to (Profile.vm_user_id) is only ever set
after both sides are proven:
  - automatically, when the token carries a Google-verified email that matches a portfolio account
    which itself signs in with Google (so the email was verified by Google on both sides);
  - otherwise by the person: their old portfolio password (or old Google sign-in) once,
    or by connecting while already signed in here, or by starting a new portfolio.
The old username/password and Google sign-in keep working alongside.
"""
from functools import lru_cache

import jwt
from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .account_lifecycle import sweep_daily
from .auth_views import (
    DEFAULT_DISPLAY_PIC,
    RESERVED_USERNAMES,
    USERNAME_RULE,
    _free_username,
    _google_claims,
    _signed_in,
)
from .sharing_views import turn_off_sharing
from .models import DeletedAccount, Profile

# Accounts made with just a username get a stand-in address like this; it is not a real email.
SYNTHETIC_EMAIL_DOMAIN = "@no-email."


class VMTokenError(Exception):
    """The token is missing, forged, expired or from another project."""


@lru_cache(maxsize=4)
def _jwks_client(url):
    return jwt.PyJWKClient(f"{url}/auth/v1/.well-known/jwks.json", cache_keys=True, lifespan=3600)


def verify_vm_token(token):
    """The claims of a genuine Vectored Matrix (Supabase) access token, else VMTokenError."""
    url = settings.VM_SUPABASE_URL
    if not isinstance(token, str) or not token:
        raise VMTokenError("access_token is required.")
    try:
        key = _jwks_client(url).get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            key,
            algorithms=["ES256", "RS256"],
            audience="authenticated",
            issuer=f"{url}/auth/v1",
            leeway=10,
            options={"require": ["exp", "sub", "iss", "aud"]},
        )
    except (jwt.PyJWTError, jwt.PyJWKClientError) as exc:
        raise VMTokenError("Vectored Matrix sign-in failed. Please try again.") from exc
    if not claims.get("sub"):
        raise VMTokenError("Vectored Matrix sign-in failed. Please try again.")
    return claims


def _identity(claims):
    """The parts of the token this site uses."""
    meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    email = str(claims.get("email") or "").strip()
    if SYNTHETIC_EMAIL_DOMAIN in email:
        email = ""  # a username-only account: there is no real email
    providers = set(app_meta.get("providers") or []) | {app_meta.get("provider")}
    full = str(meta.get("full_name") or meta.get("name") or "").strip()
    given = str(meta.get("given_name") or (full.split(" ")[0] if full else "")).strip()[:150]
    family = str(meta.get("family_name") or (" ".join(full.split(" ")[1:]) if full else "")).strip()[:150]
    picture = str(meta.get("avatar_url") or meta.get("picture") or "")
    return {
        "id": str(claims["sub"]),
        "email": email,
        # Google vouched for this email (Supabase passes Google's email_verified through)
        "google_email": email if ("google" in providers and meta.get("email_verified") is True) else "",
        "username": str(meta.get("username") or "").strip(),
        "given": given,
        "family": family,
        "picture": picture if picture.startswith("https://") else "",
    }


def _claims_or_error(request):
    """(identity, None) or (None, error response)."""
    if not settings.VM_SUPABASE_URL:
        return None, Response({"detail": "Vectored Matrix sign-in is not set up."}, status=503)
    try:
        return _identity(verify_vm_token(request.data.get("access_token"))), None
    except VMTokenError as exc:
        return None, Response({"detail": str(exc)}, status=401)


def _active_or_error(user):
    if not user.is_active:
        return Response({"detail": "This account is switched off."}, status=403)
    return None


def _link(profile, vm_id):
    """Ties `profile` to the Vectored Matrix account; None, or an error response if either side is taken."""
    if profile.vm_user_id and profile.vm_user_id != vm_id:
        return Response({"detail": "This portfolio account is already linked to a different Vectored Matrix account."}, status=409)
    if Profile.objects.filter(vm_user_id=vm_id).exclude(pk=profile.pk).exists():
        return Response({"detail": "That Vectored Matrix account is already linked to another portfolio account."}, status=409)
    profile.vm_user_id = vm_id
    try:
        profile.save(update_fields=["vm_user_id"])
    except IntegrityError:  # linked by someone else at the same moment
        return Response({"detail": "That Vectored Matrix account is already linked to another portfolio account."}, status=409)
    return None


def _username_for(identity):
    """The Vectored Matrix username when it works as a web address here and is free, else one made from the name."""
    wanted = identity["username"]
    if (
        USERNAME_RULE.match(wanted)
        and wanted.lower() not in RESERVED_USERNAMES
        and not User.objects.filter(username__iexact=wanted).exists()
        and not DeletedAccount.objects.filter(username=wanted.lower()).exists()
    ):
        return wanted
    return _free_username(identity["given"] or wanted or "user", identity["family"])


class VMSignInView(APIView):
    """
    POST {access_token}
      200 {username, linked: "existing" | "email"} - signed in (cookies set)
      200 {needs_link: true, suggested_username, name} - no portfolio account linked yet: the page
          then offers "link my existing account" (auth/vmatrix/link) or "start a new one" (auth/vmatrix/create)
    """
    name = "auth_vmatrix"
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    def post(self, request):
        identity, problem = _claims_or_error(request)
        if problem:
            return problem
        sweep_daily()

        profile = Profile.objects.select_related("user").filter(vm_user_id=identity["id"]).first()
        if profile is not None:
            return _active_or_error(profile.user) or _signed_in(Response({"username": profile.user.username, "linked": "existing"}), profile.user)

        if identity["google_email"]:
            matches = list(
                Profile.objects.select_related("user").filter(
                    user__email__iexact=identity["google_email"], google_sub__isnull=False, vm_user_id__isnull=True
                )[:2]
            )
            if len(matches) == 1:
                profile = matches[0]
                problem = _active_or_error(profile.user) or _link(profile, identity["id"])
                if problem:
                    return problem
                return _signed_in(Response({"username": profile.user.username, "linked": "email"}), profile.user)

        name = " ".join(part for part in (identity["given"], identity["family"]) if part)
        return Response({"needs_link": True, "suggested_username": _username_for(identity), "name": name})


class VMLinkView(APIView):
    """
    POST {access_token, username, password} or {access_token, credential}: proves the person owns an
    existing portfolio account (its password, or its Google sign-in), links it, and signs in.
    """
    name = "auth_vmatrix_link"
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    def post(self, request):
        identity, problem = _claims_or_error(request)
        if problem:
            return problem
        if request.data.get("credential"):
            claims, problem = _google_claims(request)
            if problem:
                return problem
            profile = Profile.objects.select_related("user").filter(google_sub=claims["sub"]).first()
            if profile is None:
                return Response({"detail": "No portfolio account signs in with that Google account."}, status=404)
            user = profile.user
        else:
            user = authenticate(request, username=request.data.get("username"), password=request.data.get("password"))
            if user is None:
                return Response({"detail": "That portfolio username and password do not match."}, status=401)
            profile = Profile.objects.filter(user=user).first()
            if profile is None:
                return Response({"detail": "This account has no profile."}, status=400)
        problem = _active_or_error(user) or _link(profile, identity["id"])
        if problem:
            return problem
        return _signed_in(Response({"username": user.username, "linked": "proved"}), user)


class VMCreateView(APIView):
    """POST {access_token}: a new portfolio account for this Vectored Matrix account (one portfolio, like any sign-up)."""
    name = "auth_vmatrix_create"
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "signup"

    def post(self, request):
        identity, problem = _claims_or_error(request)
        if problem:
            return problem
        if Profile.objects.filter(vm_user_id=identity["id"]).exists():
            return Response({"detail": "This Vectored Matrix account already has a portfolio account. Sign in instead."}, status=409)
        try:
            with transaction.atomic():
                user = User(
                    username=_username_for(identity),
                    first_name=identity["given"],
                    last_name=identity["family"],
                    email=identity["email"],
                )
                user.set_unusable_password()  # signs in through Vectored Matrix
                user.save()
                Profile.objects.create(
                    user=user,
                    display_pic=identity["picture"] or DEFAULT_DISPLAY_PIC,
                    max_portfolios=1,
                    vm_user_id=identity["id"],
                )
        except IntegrityError:  # the same account, or the same username, at the same moment
            return Response({"detail": "That did not work - please try again."}, status=409)
        return _signed_in(Response({"username": user.username, "created": True}, status=201), user)


class VMConnectView(APIView):
    """
    The signed-in account's Vectored Matrix connection.
      POST {access_token}: connect it (the person is already signed in here, so this account is theirs).
      DELETE: disconnect - only while another way in exists (a password or Google), so nobody is locked out.
    """
    name = "auth_vmatrix_connect"
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "signup"

    def post(self, request):
        identity, problem = _claims_or_error(request)
        if problem:
            return problem
        profile = Profile.objects.filter(user=request.user).first()
        if profile is None:
            return Response({"detail": "This account has no profile."}, status=400)
        problem = _link(profile, identity["id"])
        return problem or Response({"vmatrix": True})

    def delete(self, request):
        profile = Profile.objects.filter(user=request.user).first()
        if profile is None or not profile.vm_user_id:
            return Response({"vmatrix": False})
        if not (request.user.has_usable_password() or profile.google_sub):
            return Response({"detail": "Set a password first, or you would have no way to sign in."}, status=400)
        profile.vm_user_id = None
        profile.save(update_fields=["vm_user_id"])
        turn_off_sharing(profile)   # the companies can no longer tell whose it is
        return Response({"vmatrix": False})
