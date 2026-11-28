from django.apps import AppConfig


class SocialFeedConfig(AppConfig):
    """Django application configuration for cross-portal collab posts, @mentions, and Explore feed."""

    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.social_feed'
    verbose_name = 'Social Feed & Collab Posts'
