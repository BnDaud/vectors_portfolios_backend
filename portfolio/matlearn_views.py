"""
Sharing portfolios with MatLearn (Vectored Matrix's learning platform).

The owner decides, per portfolio, with three switches on their account page:
  show     - shown on their MatLearn profile (a summary and a link to the public page)
  recruit  - MatLearn staff may read the full CV, read-only, to find tutors
  contact  - ... including the portfolio's email and phone number (only with recruit)
Switching anything on needs the account linked to Vectored Matrix (Profile.vm_user_id): that is how
MatLearn knows whose portfolio it is. Disconnecting Vectored Matrix turns everything off.

MatLearn reads only what is switched on, server to server, with a secret key (MATLEARN_FEED_KEY in
the X-MatLearn-Key header) that never reaches a browser. Every CV it opens is logged, and the owner
sees how many times MatLearn recruiters looked.
"""
import hmac

from django.conf import settings
from django.db.models import Count, Max, Q
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import resume_builder
from .models import MatLearnView, PortfolioTrack, Profile

SWITCHES = {"show": "matlearn_show", "recruit": "matlearn_recruit", "contact": "matlearn_contact"}
PAGE_MAX = 50


# --- the owner's switches --------------------------------------------------------------------


def _sharing_item(track, views=0, last_viewed=None):
    return {
        "id": track.id,
        "name": track.name,
        "slug": track.slug,
        "show": track.matlearn_show,
        "recruit": track.matlearn_recruit,
        "contact": track.matlearn_contact,
        "views": views,
        "last_viewed": last_viewed,
    }


def turn_off_sharing(profile):
    """Every portfolio of `profile` stops being shared (used when Vectored Matrix is disconnected)."""
    PortfolioTrack.objects.filter(profile=profile).update(matlearn_show=False, matlearn_recruit=False, matlearn_contact=False)


class SharingView(APIView):
    """GET: the signed-in owner's portfolios with their MatLearn switches and recruiter view counts."""
    name = "matlearn_sharing"
    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = Profile.objects.filter(user=request.user).first()
        if profile is None:
            return Response({"detail": "This account has no profile."}, status=400)
        tracks = PortfolioTrack.objects.filter(profile=profile).annotate(
            view_count=Count("matlearn_views"), last_view=Max("matlearn_views__created_at")
        )
        return Response({
            "linked": bool(profile.vm_user_id),
            "portfolios": [_sharing_item(t, t.view_count, t.last_view) for t in tracks],
        })


class SharingUpdateView(APIView):
    """PATCH {show?, recruit?, contact?} for one of the signed-in owner's portfolios."""
    name = "matlearn_sharing_update"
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
        if not track.matlearn_recruit:
            track.matlearn_contact = False   # contact details only ever go with the CV
        if (track.matlearn_show or track.matlearn_recruit) and not track.profile.vm_user_id:
            return Response({"detail": "Connect Vectored Matrix first, so MatLearn knows this portfolio is yours."}, status=400)
        track.save(update_fields=list(SWITCHES.values()))
        stats = track.matlearn_views.aggregate(n=Count("id"), last=Max("created_at"))
        return Response(_sharing_item(track, stats["n"], stats["last"]))


# --- MatLearn's server-to-server feed ------------------------------------------------------------


def _feed_problem(request):
    """None when the request carries MatLearn's key, else the response to send."""
    expected = settings.MATLEARN_FEED_KEY
    if not expected:
        return Response({"detail": "The MatLearn feed is not set up."}, status=503)
    given = request.headers.get("X-MatLearn-Key") or ""
    if not hmac.compare_digest(given.encode(), expected.encode()):
        return Response({"detail": "Not allowed."}, status=403)
    return None


def _live(queryset):
    """Only portfolios of active accounts that are linked to Vectored Matrix."""
    return queryset.filter(profile__user__is_active=True, profile__vm_user_id__isnull=False)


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


def _related(queryset):
    return queryset.select_related("profile__user", "about")


class FeedPersonView(APIView):
    """GET: the portfolios one Vectored Matrix account chose to show on MatLearn (for their MatLearn profile)."""
    name = "matlearn_feed_person"
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, vm_user_id):
        problem = _feed_problem(request)
        if problem:
            return problem
        profile = Profile.objects.filter(vm_user_id=vm_user_id, user__is_active=True).first()
        if profile is None:
            return Response({"has_account": False, "portfolios": []})
        shown = _related(PortfolioTrack.objects.filter(profile=profile, matlearn_show=True))
        return Response({"has_account": True, "portfolios": [_summary(t) for t in shown]})


class FeedRecruitListView(APIView):
    """GET ?q=&location=&limit=&offset=: CVs shared for recruitment (summaries only, no contact details)."""
    name = "matlearn_feed_recruit"
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        problem = _feed_problem(request)
        if problem:
            return problem
        try:
            limit = max(1, min(PAGE_MAX, int(request.query_params.get("limit", 20))))
            offset = max(0, int(request.query_params.get("offset", 0)))
        except ValueError:
            return Response({"detail": "limit and offset must be numbers."}, status=400)
        tracks = _live(PortfolioTrack.objects.filter(matlearn_recruit=True))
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
    """GET ?viewer=<staff name>: one shared CV, read-only. Contact details only if the owner allowed them. Logged."""
    name = "matlearn_feed_recruit_detail"
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, pk):
        problem = _feed_problem(request)
        if problem:
            return problem
        track = _live(_related(PortfolioTrack.objects.filter(pk=pk, matlearn_recruit=True))).first()
        if track is None:
            return Response({"detail": "Not shared."}, status=404)
        cv = resume_builder.collect(track, settings.SITE_URL)
        cv.pop("today", None)
        if not track.matlearn_contact:
            cv["contact"] = [track.location] if track.location else []
        MatLearnView.objects.create(track=track, viewer=str(request.query_params.get("viewer", ""))[:150])
        return Response({**_summary(track), "contact_shared": track.matlearn_contact, "cv": cv})
