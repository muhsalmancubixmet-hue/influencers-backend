"""URL routing for version 1 of the Social Feed, @Mentions, Collab Invites, and Bookmarks API."""

from django.urls import path

from apps.social_feed.api.v1.views import (
    AdminSocialPostDetailView,
    AdminSocialPostListView,
    CollabInboxListView,
    CollabInviteRespondView,
    FeedMediaPresignView,
    FeedMediaRegisterView,
    FeedMediaUploadView,
    MentionSearchView,
    PublicBusinessShowcaseView,
    PublicCreatorPostsView,
    PublicFeedDetailView,
    PublicFeedListView,
    PublicPostMetricTrackView,
    SavedPostListView,
    SocialPostDetailView,
    SocialPostListCreateView,
    SocialPostReportView,
    SocialPostToggleSaveView,
)

urlpatterns = [
    # Unified @mention autocomplete search across Creators and Businesses
    path('mentions/search/', MentionSearchView.as_view(), name='mentions_search'),

    # Authenticated media upload (Images up to 15 MB, Videos up to 150 MB unrestricted duration)
    path('posts/media/upload/', FeedMediaUploadView.as_view(), name='posts_media_upload'),
    path('posts/media/presign/', FeedMediaPresignView.as_view(), name='posts_media_presign'),
    path('posts/media/register/', FeedMediaRegisterView.as_view(), name='posts_media_register'),

    # Authenticated Creator & Business post publishing, collab inbox, and bookmarks
    path('posts/', SocialPostListCreateView.as_view(), name='social_posts_list_create'),
    path('posts/collab-requests/', CollabInboxListView.as_view(), name='social_posts_collab_requests'),
    path('posts/saved/', SavedPostListView.as_view(), name='social_posts_saved_list'),
    path('posts/<uuid:pk>/', SocialPostDetailView.as_view(), name='social_post_detail'),
    path('posts/<uuid:pk>/collab-respond/', CollabInviteRespondView.as_view(), name='social_post_collab_respond'),
    path('posts/<uuid:pk>/toggle-save/', SocialPostToggleSaveView.as_view(), name='social_post_toggle_save'),
    path('posts/<uuid:pk>/report/', SocialPostReportView.as_view(), name='social_post_report'),

    # Public Explore feed & profile showcase endpoints (kerala-creator-collab)
    path('public/feed/', PublicFeedListView.as_view(), name='public_social_feed'),
    path('public/posts/<uuid:pk>/', PublicFeedDetailView.as_view(), name='public_social_post_detail'),
    path('public/posts/<uuid:pk>/track/', PublicPostMetricTrackView.as_view(), name='public_social_post_track'),
    path('public/creators/<str:slug>/posts/', PublicCreatorPostsView.as_view(), name='public_creator_social_posts'),
    path('public/businesses/<str:slug>/', PublicBusinessShowcaseView.as_view(), name='public_business_showcase'),

    # Admin moderation endpoints
    path('admin/posts/', AdminSocialPostListView.as_view(), name='admin_social_posts_list'),
    path('admin/posts/<uuid:pk>/', AdminSocialPostDetailView.as_view(), name='admin_social_post_detail'),
]
