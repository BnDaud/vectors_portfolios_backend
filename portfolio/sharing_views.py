"""
Sharing portfolios with the Vectored Matrix group (recruitment across every company, and display
on a company's own platform such as MatLearn).

The owner decides, per portfolio, with switches on their account page:
  recruit          - recruiters of any Vectored Matrix company may read the full CV, read-only
  contact          - ... including the portfolio's email and phone number (only with recruit)
  show_on_matlearn - shown on their MatLearn profile (a summary and a link to the public page)
Switching anything on needs the account linked to Vectored Matrix (Profile.vm_user_id): that is how
a company knows whose portfolio it is. Disconnecting Vectored Matrix turns everything off.

Companies read only what is switched on, server to server, each with its own secret (FEED_KEYS,
sent as X-Feed-Key) that never reaches a browser, so one company can be cut off on its own. Every
CV opened is logged with the company and the viewer, and the owner sees it.
"""
import hmac

from django.conf import settings
from django.db.models import Count, Max, Q
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import resume_builder
from .models import PortfolioTrack, Profile, RecruiterView

# body key -> model field, for the owner's switches
SWITCHES = {"recruit": "vm_recruit", "contact": "vm_contact", "show_on_matlearn": "show_on_matlearn"}
# which display switch each company's platform reads (more companies can be added here)
SHOW_FIELD_FOR = {"matlearn": "show_on_matlearn"}
PAGE_MAX = 50


# --- the owner's switches --------------------------------------------------------------------


def _views_by_company(track):
    rows = track.recruiter_views.values("company").annotate(n=Count("id")).order_by("company")
    return {row["company"]: row["n"] for row in rows}


def _sharing_item(track):
    last = track.recruiter_views.aggregate(last=Max("created_at"))["last"]
    by_company = _views_by_company(track)
    return {
        "id": track.id,
        "name": track.name,
        "slug": track.slug,
        "recruit": track.vm_recruit,
        "contact": track.vm_contact,
        "show_on_matlearn": track.show_on_matlearn,
        "views": sum(by_company.values()),
        "views_by_company": by_company,
        "last_viewed": last,
    }


def turn_off_sharing(profile):
    """Every portfolio of `profile` stops being shared (used when Vectored Matrix is disconnected)."""
    PortfolioTrack.objects.filter(profile=profile).update(**{field: False for field in SWITCHES.values()})


class SharingView(APIView):
    """GET: the signed-in owner's portfolios with their sharing switches and recruiter views."""
    name = "sharing"
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = Profile.objects.filter(user=request.user).first()
        if profile is None:
            return Response({"detail": "This account has no profile."}, status=400)
        tracks = PortfolioTrack.objects.filter(profile=profile)
        return Response({"linked": bool(profile.vm_user_id), "portfolios": [_sharing_item(t) for t in tracks]})


class SharingUpdateView(APIView):
    """PATCH {recruit?, contact?, show_on_matlearn?} for one of the signed-in owner's portfolios."""
    name = "sharing_update"
    permission_classes = [IsAuthenticated]

    def patch(self, request, pk):
        track = PortfolioTrack.objects.select_related("profile").filter(pk=pk, profile__user=request.user).first()
        if track is None:   # someone else's, or no such portfolio: the same answer
            return Response({"detail": "Portfolio not found."}, status=404)
        changes = {}
        for key, field in SWITCHES.items():
            if key in request.data:
                value = request.data[key]
                if not isinstance(value, bool):
                    return Response({key: ["Must be true or false."]}, status=400)
                changes[field] = value
        if not changes:
            return Response({"detail": "Nothing to change."}, status=400)
        for field, value in changes.items():
            setattr(track, field, value)
        if not track.vm_recruit:
            track.vm_contact = False   # contact details only ever go with the CV
        if (track.vm_recruit or track.show_on_matlearn) and not track.profile.vm_user_id:
            return Response({"detail": "Connect Vectored Matrix first, so the companies know this portfolio is yours."}, status=400)
        track.save(update_fields=list(SWITCHES.values()))
        return Response(_sharing_item(track))


# --- the companies' server-to-server feed ------------------------------------------------------


def _company_or_problem(request):
    """(company, None) for a known feed key, else (None, the response to send)."""
    if not settings.FEED_KEYS:
        return None, Response({"detail": "The feed is not set up."}, status=503)
    given = (request.headers.get("X-Feed-Key") or "").encode()
    for company, key in settings.FEED_KEYS.items():
        if hmac.compare_digest(given, key.encode()):
            return company, None
    return None, Response({"detail": "Not allowed."}, status=403)


def _live(queryset):
    """Only portfolios of active accounts that are linked to Vectored Matrix."""
    return queryset.filter(profile__user__is_active=True, profile__vm_user_id__isnull=False)


def _related(queryset):
    return queryset.select_related("profile__user", "about")


def _summary(track):
    about = getattr(track, "about", None)
    user = track.profile.user
    return {
        "id": track.id,
        "username": user.username,
        "name": f"{user.first_name} {user.last_name}".strip() or user.username,
        "portfolio": track.name,
        "skill": about.skill if about else "",
        "years_of_experience": about.years_of_experience if about else 0,
        "location": track.location,
        "photo_url": track.display_pic or track.profile.display_pic,
        "url": f"{settings.SITE_URL}{resume_builder.portfolio_path(track)}",
        "updated_at": track.updated_at,
    }


class FeedPersonView(APIView):
    """GET: the portfolios one Vectored Matrix account chose to show on the calling company's platform."""
    name = "feed_person"
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, vm_user_id):
        company, problem = _company_or_problem(request)
        if problem:
            return problem
        profile = Profile.objects.filter(vm_user_id=vm_user_id, user__is_active=True).first()
        if profile is None:
            return Response({"has_account": False, "portfolios": []})
        field = SHOW_FIELD_FOR.get(company)
        shown = _related(PortfolioTrack.objects.filter(profile=profile, **{field: True})) if field else []
        return Response({"has_account": True, "portfolios": [_summary(t) for t in shown]})


class FeedRecruitListView(APIView):
    """GET ?q=&location=&limit=&offset=: CVs shared with Vectored Matrix recruiters (summaries, no contact details)."""
    name = "feed_recruit"
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        _company, problem = _company_or_problem(request)
        if problem:
            return problem
        try:
            limit = max(1, min(PAGE_MAX, int(request.query_params.get("limit", 20))))
            offset = max(0, int(request.query_params.get("offset", 0)))
        except ValueError:
            return Response({"detail": "limit and offset must be numbers."}, status=400)
        tracks = _live(PortfolioTrack.objects.filter(vm_recruit=True))
        q = " ".join(str(request.query_params.get("q", "")).split())[:100]
        if q:
            tracks = tracks.filter(
                Q(name__icontains=q)
                | Q(about__skill__icontains=q)
                | Q(about__description__icontains=q)
                | Q(about__proficiency__skill_name__icontains=q)
                | Q(about__resume__post__icontains=q)
                | Q(about__school__degree__icontains=q)
                | Q(profile__user__first_name__icontains=q)
                | Q(profile__user__last_name__icontains=q)
            ).distinct()
        location = " ".join(str(request.query_params.get("location", "")).split())[:80]
        if location:
            tracks = tracks.filter(location__icontains=location)
        total = tracks.count()
        page = _related(tracks).order_by("-updated_at", "id")[offset : offset + limit]
        return Response({"total": total, "items": [_summary(t) for t in page]})


class FeedRecruitDetailView(APIView):
    """GET ?viewer=<staff name>: one shared CV, read-only. Contact details only if allowed. Logged."""
    name = "feed_recruit_detail"
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, pk):
        company, problem = _company_or_problem(request)
        if problem:
            return problem
        track = _live(_related(PortfolioTrack.objects.filter(pk=pk, vm_recruit=True))).first()
        if track is None:
            return Response({"detail": "Not shared."}, status=404)
        cv = resume_builder.collect(track, settings.SITE_URL)
        cv.pop("today", None)
        if not track.vm_contact:
            cv["contact"] = [track.location] if track.location else []
        RecruiterView.objects.create(track=track, company=company, viewer=str(request.query_params.get("viewer", ""))[:150])
        return Response({**_summary(track), "contact_shared": track.vm_contact, "cv": cv})
