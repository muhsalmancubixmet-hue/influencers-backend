"""
Comprehensive test suite for Cross-Portal Collab Posts, @Mentions, Bookmarks, 150MB Media Validation, and RBAC Moderation.
"""

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from unittest.mock import patch

from apps.accounts.models import (
    AccessLevel,
    ModuleChoice,
    RolePermission,
    RoleTemplate,
    StaffProfile,
    UserRole,
)
from apps.businesses.models import BusinessProfile, BusinessStatus
from apps.common.media_utils import validate_uploaded_media_file
from apps.common.models import AuditLog, Notification
from apps.creators.models import CreatorProfile, ProfileStatus
from apps.social_feed.models import (
    CollabInviteStatus,
    PostModerationStatus,
    SocialPost,
)

User = get_user_model()


class SocialFeedWorkflowAndSecurityTests(TestCase):
    """End-to-end integration tests for Creator <-> Business Collab Posts, Mentions, Save, Media, and Moderation."""

    def setUp(self):
        self.client = APIClient()

        # Creator user & profile
        self.creator_user = User.objects.create_user(
            username='arjun_creator',
            email='arjun@example.com',
            password='StrongPassword!2026',
            role=UserRole.CREATOR,
        )
        self.creator = CreatorProfile.objects.create(
            user=self.creator_user,
            handle='arjun.vlogs',
            display_name='Arjun Vlogs',
            status=ProfileStatus.ACTIVE,
        )

        # Business user & profile (handle auto-generated on save)
        self.biz_user = User.objects.create_user(
            username='cafe_aroma_user',
            email='brand@cafearoma.com',
            password='StrongPassword!2026',
            role=UserRole.BUSINESS,
        )
        self.business = BusinessProfile.objects.create(
            user=self.biz_user,
            company_name='Cafe Aroma Kochi',
            business_type='Hospitality & Dining',
            contact_name='Riya',
            contact_email='brand@cafearoma.com',
            status=BusinessStatus.ACTIVE,
        )

        # Third-party user for unauthorized IDOR / collab accept checks
        self.other_user = User.objects.create_user(
            username='other_creator',
            email='other@example.com',
            password='StrongPassword!2026',
            role=UserRole.CREATOR,
        )
        self.other_creator = CreatorProfile.objects.create(
            user=self.other_user,
            handle='other.creator',
            display_name='Other Creator',
            status=ProfileStatus.ACTIVE,
        )

        # Staff admin with MEDIA permission for moderation tests
        self.staff_user = User.objects.create_user(
            username='mod_staff',
            email='mod@influencers.com',
            password='StrongPassword!2026',
            role=UserRole.STAFF,
        )
        role_tpl = RoleTemplate.objects.create(name='Media Moderator')
        RolePermission.objects.create(
            role_template=role_tpl,
            module=ModuleChoice.MEDIA,
            access_level=AccessLevel.MANAGE,
        )
        StaffProfile.objects.create(user=self.staff_user, role_template=role_tpl, is_active=True)

    def test_business_handle_auto_generation_and_mention_search(self):
        """Verify BusinessProfile auto-generates an @handle and unified search returns both Creator & Business."""
        self.assertEqual(self.business.handle, 'cafe_aroma_kochi')

        self.client.force_authenticate(user=self.creator_user)
        res = self.client.get('/api/v1/mentions/search/?q=ar')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        handles = {item['handle'] for item in res.data['results']}
        self.assertIn('arjun.vlogs', handles)
        self.assertIn('cafe_aroma_kochi', handles)

    def test_creator_to_business_collab_invite_and_mirroring(self):
        """
        Verify anti-spam collab workflow:
        Creator invites Business -> pending before ACCEPT -> mirrors onto Business showcase only after ACCEPT.
        """
        self.client.force_authenticate(user=self.creator_user)
        create_res = self.client.post(
            '/api/v1/posts/',
            {
                'post_type': 'REEL',
                'caption': 'Best cold brew at @cafe_aroma_kochi #kochi #coffee',
                'is_public': True,
                'media_items': [
                    {
                        'media_type': 'VIDEO',
                        'media_url': 'https://cdn.example.com/reels/aroma.mp4',
                        'aspect_ratio': '9:16',
                        'file_size_bytes': 45 * 1024 * 1024,
                        'duration_seconds': 240,
                    }
                ],
                'collaborator_user_ids': [str(self.biz_user.id)],
            },
            format='json',
        )
        self.assertEqual(create_res.status_code, status.HTTP_201_CREATED)
        post_id = create_res.data['id']
        self.assertEqual(create_res.data['post_type'], 'REEL')
        self.assertEqual(create_res.data['accepted_collaborators'], [])
        self.assertEqual(len(create_res.data['mentions']), 1)

        # Before acceptance, Business public showcase should NOT show the unaccepted collab post
        anon = APIClient()
        biz_pub_before = anon.get('/api/v1/public/businesses/cafe_aroma_kochi/')
        self.assertEqual(biz_pub_before.status_code, status.HTTP_200_OK)
        self.assertEqual(biz_pub_before.data['count'], 0)

        # Wrong user cannot accept Business's invite
        self.client.force_authenticate(user=self.other_user)
        bad_accept = self.client.post(
            f'/api/v1/posts/{post_id}/collab-respond/', {'action': 'ACCEPT'}, format='json'
        )
        self.assertEqual(bad_accept.status_code, status.HTTP_400_BAD_REQUEST)

        # Business checks inbox & accepts collab
        self.client.force_authenticate(user=self.biz_user)
        inbox = self.client.get('/api/v1/posts/collab-requests/?relation_type=COLLAB_INVITE&status=PENDING')
        self.assertEqual(inbox.status_code, status.HTTP_200_OK)
        self.assertEqual(inbox.data['count'], 1)

        accept_res = self.client.post(
            f'/api/v1/posts/{post_id}/collab-respond/', {'action': 'ACCEPT'}, format='json'
        )
        self.assertEqual(accept_res.status_code, status.HTTP_200_OK)
        self.assertEqual(accept_res.data['invite_status'], CollabInviteStatus.ACCEPTED)

        # After acceptance, Business public showcase AND public Explore feed both expose co-author link
        biz_pub_after = anon.get('/api/v1/public/businesses/cafe_aroma_kochi/')
        self.assertEqual(biz_pub_after.status_code, status.HTTP_200_OK)
        self.assertEqual(biz_pub_after.data['count'], 1)
        self.assertEqual(
            biz_pub_after.data['results'][0]['accepted_collaborators'][0]['handle'],
            'cafe_aroma_kochi',
        )

        # Creator received acceptance notification
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.creator_user, title__icontains='accepted your Collab Post'
            ).exists()
        )

    def test_business_to_creator_bidirectional_collab(self):
        """Verify Business Suite can publish a post and invite a Creator collaborator cleanly."""
        self.client.force_authenticate(user=self.biz_user)
        res = self.client.post(
            '/api/v1/posts/',
            {
                'post_type': 'IMAGE',
                'caption': 'New launch shoot with @arjun.vlogs',
                'is_public': True,
                'media_items': [
                    {
                        'media_type': 'IMAGE',
                        'media_url': 'https://cdn.example.com/launch.jpg',
                        'aspect_ratio': '4:5',
                    }
                ],
                'collaborator_user_ids': [str(self.creator_user.id)],
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        post_id = res.data['id']

        self.client.force_authenticate(user=self.creator_user)
        acc = self.client.post(
            f'/api/v1/posts/{post_id}/collab-respond/', {'action': 'ACCEPT'}, format='json'
        )
        self.assertEqual(acc.status_code, status.HTTP_200_OK)

        pub_creator = APIClient().get('/api/v1/public/creators/arjun.vlogs/posts/')
        self.assertEqual(pub_creator.status_code, status.HTTP_200_OK)
        self.assertEqual(pub_creator.data['count'], 1)
        self.assertEqual(pub_creator.data['results'][0]['author']['role'], 'BUSINESS')

    def test_bookmark_save_toggle_and_saved_list(self):
        """Verify Save/Bookmark toggle atomically tracks saves_count and saved list."""
        self.client.force_authenticate(user=self.creator_user)
        create_res = self.client.post(
            '/api/v1/posts/',
            {
                'post_type': 'IMAGE',
                'caption': 'Sunset frame',
                'media_items': [{'media_type': 'IMAGE', 'media_url': 'https://cdn.example.com/sunset.jpg'}],
            },
            format='json',
        )
        post_id = create_res.data['id']

        self.client.force_authenticate(user=self.biz_user)
        save_on = self.client.post(f'/api/v1/posts/{post_id}/toggle-save/')
        self.assertEqual(save_on.status_code, status.HTTP_200_OK)
        self.assertTrue(save_on.data['is_saved'])
        self.assertEqual(save_on.data['saves_count'], 1)

        saved_list = self.client.get('/api/v1/posts/saved/')
        self.assertEqual(saved_list.status_code, status.HTTP_200_OK)
        self.assertEqual(saved_list.data['count'], 1)
        self.assertTrue(saved_list.data['results'][0]['is_saved'])

        save_off = self.client.post(f'/api/v1/posts/{post_id}/toggle-save/')
        self.assertFalse(save_off.data['is_saved'])
        self.assertEqual(save_off.data['saves_count'], 0)

    def test_video_unlimited_size_and_extension_security(self):
        """Verify valid MP4/MOV videos of large size (e.g. 500 MB) are accepted while XSS SVG uploads are blocked."""
        valid_mp4 = SimpleUploadedFile('reel.mp4', b'\x00\x00\x00\x18ftypmp42' + b'\x00' * 128, content_type='video/mp4')
        ext, kind = validate_uploaded_media_file(valid_mp4)
        self.assertEqual((ext, kind), ('.mp4', 'VIDEO'))

        # Simulate large 500 MB video upload (unlimited video ceiling)
        large_video = SimpleUploadedFile('long_shoot.mp4', b'\x00\x00\x00\x18ftypmp42' + b'\x00' * 64, content_type='video/mp4')
        large_video.size = 500 * 1024 * 1024
        ext2, kind2 = validate_uploaded_media_file(large_video)
        self.assertEqual((ext2, kind2), ('.mp4', 'VIDEO'))

        svg_xss = SimpleUploadedFile('evil.svg', b'<svg onload="alert(1)"/>', content_type='image/svg+xml')
        with self.assertRaises(ValidationError):
            validate_uploaded_media_file(svg_xss)

    def test_external_platform_links_and_share_counter_tracking(self):
        """Verify post external_links accept valid http/https platform URLs, reject XSS URLs, and track shares_count."""
        self.client.force_authenticate(user=self.creator_user)
        bad_res = self.client.post(
            '/api/v1/posts/',
            {
                'post_type': 'REEL',
                'caption': 'Bad link test',
                'media_items': [{'media_type': 'VIDEO', 'media_url': 'https://cdn.example.com/v.mp4'}],
                'external_links': [{'platform': 'Instagram', 'url': 'javascript:alert(1)'}],
            },
            format='json',
        )
        self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST)

        good_res = self.client.post(
            '/api/v1/posts/',
            {
                'post_type': 'REEL',
                'caption': 'Multi platform collab showcase',
                'media_items': [{'media_type': 'VIDEO', 'media_url': 'https://cdn.example.com/v.mp4'}],
                'external_links': [
                    {'platform': 'Instagram', 'label': 'Watch Reel', 'url': 'https://instagram.com/reel/abc123'},
                    {'platform': 'YouTube', 'label': 'Full Vlog', 'url': 'https://youtube.com/watch?v=xyz'},
                ],
            },
            format='json',
        )
        self.assertEqual(good_res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(good_res.data['external_links']), 2)
        post_id = good_res.data['id']

        track_res = APIClient().post(
            f'/api/v1/public/posts/{post_id}/track/',
            {'action': 'share'},
            format='json',
        )
        self.assertEqual(track_res.status_code, status.HTTP_200_OK)
        self.assertEqual(track_res.data['shares_count'], 1)

    def test_owner_mutation_idor_and_admin_moderation_rbac(self):
        """Verify non-owners cannot delete posts and staff RBAC moderates reported posts."""
        self.client.force_authenticate(user=self.creator_user)
        create_res = self.client.post(
            '/api/v1/posts/',
            {
                'post_type': 'IMAGE',
                'caption': 'Campaign shoot',
                'media_items': [{'media_type': 'IMAGE', 'media_url': 'https://cdn.example.com/a.jpg'}],
            },
            format='json',
        )
        post_id = create_res.data['id']

        # IDOR protection: other creator cannot DELETE or PATCH
        self.client.force_authenticate(user=self.other_user)
        del_res = self.client.delete(f'/api/v1/posts/{post_id}/')
        self.assertEqual(del_res.status_code, status.HTTP_404_NOT_FOUND)

        # Report post
        rep_res = self.client.post(
            f'/api/v1/posts/{post_id}/report/',
            {'reason': 'Unauthorized Brand Tag'},
            format='json',
        )
        self.assertEqual(rep_res.status_code, status.HTTP_201_CREATED)

        # Non-staff cannot access admin moderation endpoint
        forbidden = self.client.patch(
            f'/api/v1/admin/posts/{post_id}/',
            {'moderation_status': 'REMOVED'},
            format='json',
        )
        self.assertEqual(forbidden.status_code, status.HTTP_403_FORBIDDEN)

        # Staff admin moderates post -> removed from public feed + AuditLog recorded
        self.client.force_authenticate(user=self.staff_user)
        mod_res = self.client.patch(
            f'/api/v1/admin/posts/{post_id}/',
            {'moderation_status': 'REMOVED', 'note': 'Policy violation test'},
            format='json',
        )
        self.assertEqual(mod_res.status_code, status.HTTP_200_OK)
        self.assertEqual(mod_res.data['moderation_status'], PostModerationStatus.REMOVED)
        self.assertEqual(APIClient().get('/api/v1/public/feed/').data['count'], 0)
        self.assertTrue(
            AuditLog.objects.filter(action='MODERATE_SOCIAL_POST', entity_id=post_id).exists()
        )

    def test_video_poster_thumbnail_task_graceful_skip_without_ffmpeg(self):
        """Verify async video poster Celery task skips cleanly without error when ffmpeg binary is absent."""
        from apps.social_feed.models import PostMediaItem
        from apps.social_feed.tasks import generate_video_poster_thumbnail_task

        post = SocialPost.objects.create(
            author_user=self.creator_user,
            author_role='CREATOR',
            creator_profile=self.creator,
            post_type='REEL',
            caption='Test clip',
        )
        media = PostMediaItem.objects.create(
            post=post,
            media_type='VIDEO',
            media_url='https://cdn.example.com/clip.mp4',
        )

        with patch('apps.social_feed.tasks.shutil.which', return_value=None):
            result = generate_video_poster_thumbnail_task(str(media.id))
        self.assertFalse(result)

    def test_public_metric_tracking_save_unsave_and_media_byte_range_streaming(self):
        """Verify view/share/save/unsave atomic persistence and RFC 7233 206 Range media streaming."""
        import os
        import tempfile
        from django.test import override_settings

        post = SocialPost.objects.create(
            author_user=self.creator_user,
            author_role='CREATOR',
            creator_profile=self.creator,
            post_type='REEL',
            caption='Range & metric test reel',
        )

        # Verify view, share, save, unsave clamp, and invalid action handling
        anon = APIClient()
        v_res = anon.post(f'/api/v1/public/posts/{post.id}/track/', {'action': 'view'}, format='json')
        self.assertEqual(v_res.status_code, status.HTTP_200_OK)
        self.assertEqual(v_res.data['views_count'], 1)

        s_res = anon.post(f'/api/v1/public/posts/{post.id}/track/', {'action': 'save'}, format='json')
        self.assertEqual(s_res.status_code, status.HTTP_200_OK)
        self.assertEqual(s_res.data['saves_count'], 1)

        u_res = anon.post(f'/api/v1/public/posts/{post.id}/track/', {'action': 'unsave'}, format='json')
        self.assertEqual(u_res.status_code, status.HTTP_200_OK)
        self.assertEqual(u_res.data['saves_count'], 0)

        u2_res = anon.post(f'/api/v1/public/posts/{post.id}/track/', {'action': 'unsave'}, format='json')
        self.assertEqual(u2_res.status_code, status.HTTP_200_OK)
        self.assertEqual(u2_res.data['saves_count'], 0)

        bad_res = anon.post(f'/api/v1/public/posts/{post.id}/track/', {'action': 'invalid'}, format='json')
        self.assertEqual(bad_res.status_code, status.HTTP_400_BAD_REQUEST)

        # Verify byte-range streaming returns 206 Partial Content and rejects path traversal
        with tempfile.TemporaryDirectory() as tmp_media:
            sample_path = os.path.join(tmp_media, 'sample.mp4')
            with open(sample_path, 'wb') as fh:
                fh.write(b'0123456789ABCDEF')

            with override_settings(MEDIA_ROOT=tmp_media):
                full_resp = anon.get('/media/sample.mp4')
                self.assertEqual(full_resp.status_code, status.HTTP_200_OK)
                self.assertEqual(full_resp['Accept-Ranges'], 'bytes')
                full_resp.close()

                range_resp = anon.get('/media/sample.mp4', HTTP_RANGE='bytes=0-4')
                self.assertEqual(range_resp.status_code, status.HTTP_206_PARTIAL_CONTENT)
                self.assertEqual(range_resp['Content-Range'], 'bytes 0-4/16')
                self.assertEqual(b''.join(range_resp.streaming_content), b'01234')
                range_resp.close()

                bad_range = anon.get('/media/sample.mp4', HTTP_RANGE='bytes=99-120')
                self.assertEqual(bad_range.status_code, status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE)

                trav_resp = anon.get('/media/..%2Fsettings.py')
                self.assertEqual(trav_resp.status_code, status.HTTP_404_NOT_FOUND)

    def test_video_media_normalizes_image_post_type_to_reel(self):
        """Verify create_social_post promotes default post_type='IMAGE' to 'REEL' when primary slide is VIDEO."""
        self.client.force_authenticate(user=self.creator_user)
        res = self.client.post(
            '/api/v1/posts/',
            {
                'post_type': 'IMAGE',
                'caption': 'Video uploaded under default tab',
                'media_items': [{'media_type': 'VIDEO', 'media_url': 'https://cdn.example.com/reel.mp4'}],
            },
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['post_type'], 'REEL')
