from django.contrib import admin

from apps.social_feed.models import (
    PostCollaborator,
    PostMediaItem,
    PostReport,
    PostSave,
    SocialPost,
)

admin.site.register(SocialPost)
admin.site.register(PostMediaItem)
admin.site.register(PostCollaborator)
admin.site.register(PostSave)
admin.site.register(PostReport)
