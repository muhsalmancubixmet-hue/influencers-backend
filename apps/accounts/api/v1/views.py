from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.pagination import PageNumberPagination
from rest_framework.throttling import ScopedRateThrottle
from rest_framework_simplejwt.views import TokenObtainPairView
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.accounts.models import (
    StaffProfile,
    RoleTemplate,
    StaffInvitation,
    ModuleChoice
)
from apps.accounts.decorators import require_module_access
from apps.accounts.api.v1.serializers import (
    CustomTokenObtainPairSerializer,
    StaffProfileSerializer,
    StaffInviteSerializer,
    StaffInvitationSerializer,
    StaffInviteAcceptSerializer,
    StaffInviteRevokeSerializer,
    RoleTemplateSerializer,
    CreatorRegistrationSerializer,
    EmailVerificationSerializer,
    RevokeRegistrationSerializer,
    PasswordChangeSerializer,
    AccountDeleteSerializer
)
from apps.accounts.api.v1.services import (
    invite_staff_member,
    accept_staff_invitation,
    revoke_staff_invitation,
    update_staff_profile,
    register_creator,
    verify_creator_email,
    revoke_creator_registration
)
from apps.common.api.v1.services import record_audit_log



class CustomTokenObtainPairView(TokenObtainPairView):
    """
    Authenticate user credentials and issue SimpleJWT pair populated with
    tenancy role, staff privilege flag, and polymorphic profile identity.
    """
    serializer_class = CustomTokenObtainPairSerializer
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'


class RoleTemplateListView(APIView):
    """
    Control panel view returning standard role templates and their 14-module clearance matrix.
    """
    permission_classes = [IsAuthenticated]

    @require_module_access(ModuleChoice.SETTINGS, 'VIEW')
    def get(self, request, *args, **kwargs):
        """
        List all active role templates with permissions.
        
        :param request: Authenticated HTTP request.
        :return: JSON array of role templates and module clearances.
        """
        templates = RoleTemplate.objects.filter(is_deleted=False).prefetch_related(
            'permissions',
            'assigned_staff'
        )
        serializer = RoleTemplateSerializer(templates, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class StaffListCreateView(APIView):
    """
    List active staff members with pagination, and invite new staff members.
    """
    permission_classes = [IsAuthenticated]

    @require_module_access(ModuleChoice.SETTINGS, 'VIEW')
    def get(self, request, *args, **kwargs):
        """
        List all staff accounts with their assigned role template.
        
        :param request: Authenticated HTTP request.
        :return: Paginated list of staff members.
        """
        profiles = StaffProfile.objects.select_related('user', 'role_template').filter(
            is_deleted=False
        ).order_by('-created_at')

        # Simple search filtering
        search = request.query_params.get('search', '').strip()
        if search:
            profiles = profiles.filter(
                user__email__icontains=search
            ) | profiles.filter(
                user__first_name__icontains=search
            ) | profiles.filter(
                user__last_name__icontains=search
            )

        paginator = PageNumberPagination()
        paginator.page_size = 20
        page = paginator.paginate_queryset(profiles, request)
        serializer = StaffProfileSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)

    @require_module_access(ModuleChoice.SETTINGS, 'MANAGE')
    def post(self, request, *args, **kwargs):
        """
        Send an administrative invitation to a new staff member.
        
        :param request: Authenticated HTTP request containing email and role_template_id.
        :return: Created invitation details.
        """
        serializer = StaffInviteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        from apps.common.ws_auth import get_request_origin
        request_origin = get_request_origin(request)

        try:
            invitation = invite_staff_member(
                email=serializer.validated_data['email'],
                role_template_id=str(serializer.validated_data['role_template_id']),
                invited_by=request.user,
                first_name=serializer.validated_data.get('first_name', ''),
                last_name=serializer.validated_data.get('last_name', ''),
                frontend_base_url=request_origin
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        out_serializer = StaffInvitationSerializer(invitation)
        return Response(out_serializer.data, status=status.HTTP_201_CREATED)


class StaffInvitationListView(APIView):
    """
    List pending, active, and expired administrative staff invitations.
    Restricted to administrators with SETTINGS VIEW clearance.
    """
    permission_classes = [IsAuthenticated]

    @require_module_access(ModuleChoice.SETTINGS, 'VIEW')
    def get(self, request, *args, **kwargs):
        """
        Retrieve all unaccepted staff invitations.

        :param request: Authenticated HTTP request.
        :return: JSON array of pending staff invitations.
        """
        invitations = StaffInvitation.objects.select_related('role_template', 'invited_by').filter(
            is_deleted=False
        ).order_by('-created_at')

        serializer = StaffInvitationSerializer(invitations, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class StaffInviteAcceptView(APIView):
    """
    Public administrative onboarding endpoint for invited staff members.
    Validates token, sets account password, and issues SimpleJWT access tokens.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'

    def post(self, request, *args, **kwargs):
        """
        Redeem invitation token and activate administrative account.

        :param request: Public HTTP request containing token and password payload.
        :return: JSON response with user details and authentication credentials.
        """
        serializer = StaffInviteAcceptSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = accept_staff_invitation(
                token=str(serializer.validated_data['token']),
                password=serializer.validated_data['password'],
                first_name=serializer.validated_data.get('first_name', ''),
                last_name=serializer.validated_data.get('last_name', '')
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        user = result['user']
        staff_profile = result['staff_profile']
        role_name = staff_profile.role_template.name if staff_profile.role_template else "Admin"

        return Response({
            'detail': 'Invitation accepted successfully. Your account is now active.',
            'user': {
                'id': str(user.id),
                'email': user.email,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'role': user.role,
                'role_name': role_name,
                'is_staff': True,
                'profile_id': str(staff_profile.id),
            },
            'tokens': result['tokens']
        }, status=status.HTTP_200_OK)


class StaffInviteRevokeView(APIView):
    """
    Public administrative invitation revocation endpoint.
    Allows an invited prospective staff member or administrator to decline/revoke an invitation.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'

    def post(self, request, *args, **kwargs):
        """
        Revoke pending staff invitation using token.

        :param request: Public HTTP request containing revocation token.
        :return: JSON confirmation of invitation cancellation.
        """
        serializer = StaffInviteRevokeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = revoke_staff_invitation(
                token=str(serializer.validated_data['token'])
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        return Response(result, status=status.HTTP_200_OK)


class StaffDetailView(APIView):
    """
    Retrieve or update an individual staff profile (role reassignment, access toggle).
    """
    permission_classes = [IsAuthenticated]

    @require_module_access(ModuleChoice.SETTINGS, 'VIEW')
    def get(self, request, pk, *args, **kwargs):
        """
        Retrieve staff profile details.
        
        :param request: Authenticated HTTP request.
        :param pk: StaffProfile UUID.
        :return: StaffProfile details.
        """
        try:
            profile = StaffProfile.objects.select_related('user', 'role_template').get(
                id=pk,
                is_deleted=False
            )
        except (StaffProfile.DoesNotExist, ValueError):
            return Response({'detail': 'Staff member not found.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = StaffProfileSerializer(profile)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @require_module_access(ModuleChoice.SETTINGS, 'MANAGE')
    def patch(self, request, pk, *args, **kwargs):
        """
        Update staff role template or access status.
        
        :param request: Authenticated HTTP request.
        :param pk: StaffProfile UUID.
        :return: Updated staff profile details.
        """
        role_template_id = request.data.get('role_template_id')
        is_active = request.data.get('is_active')
        parsed_active = None
        if is_active is not None:
            if isinstance(is_active, bool):
                parsed_active = is_active
            elif isinstance(is_active, str) and is_active.strip().lower() in ('true', 'false'):
                parsed_active = is_active.strip().lower() == 'true'
            else:
                return Response({'detail': "'is_active' must be a boolean."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            profile = update_staff_profile(
                staff_profile_id=str(pk),
                role_template_id=str(role_template_id) if role_template_id else None,
                is_active=parsed_active,
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        serializer = StaffProfileSerializer(profile)
        return Response(serializer.data, status=status.HTTP_200_OK)


class CreatorRegistrationView(APIView):
    """
    Public creator onboarding endpoint.
    Accepts email, password, handle, display_name, creates inactive user and profile,
    and dispatches verification email asynchronously.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'

    def post(self, request, *args, **kwargs):
        """
        Process creator registration payload.

        :param request: Public HTTP request with creator registration credentials.
        :return: JSON response with created creator identity and status.
        """
        serializer = CreatorRegistrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        from apps.common.ws_auth import get_request_origin
        request_origin = get_request_origin(request)

        try:
            result = register_creator(
                email=serializer.validated_data['email'],
                username=serializer.validated_data['username'],
                password=serializer.validated_data.get('password'),
                frontend_base_url=request_origin
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        user = result['user']
        profile = result['profile']

        return Response({
            'detail': 'Creator registered successfully. A magic login link has been dispatched to your email.',
            'user': {
                'id': str(user.id),
                'email': user.email,
                'role': user.role,
                'is_active': user.is_active,
                'profile_id': str(profile.id),
                'handle': profile.handle,
                'display_name': profile.display_name
            }
        }, status=status.HTTP_201_CREATED)


class EmailVerificationView(APIView):
    """
    Verify creator electronic mail token, activate account, and issue SimpleJWT credentials
    for immediate one-click authenticated dashboard access.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'

    def post(self, request, *args, **kwargs):
        """
        Validate verification token, activate creator account, and return JWT tokens.

        :param request: Public HTTP request containing verification token.
        :return: JSON confirmation with user activation status and JWT access/refresh tokens.
        """
        serializer = EmailVerificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = verify_creator_email(
                token=serializer.validated_data['token'],
                email=serializer.validated_data.get('email')
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        user = result['user']
        profile = result.get('profile')

        return Response({
            'detail': 'Email verified successfully. Account is now active.',
            'access': result['access'],
            'refresh': result['refresh'],
            'user': {
                'id': str(user.id),
                'email': user.email,
                'role': user.role,
                'is_active': user.is_active,
                'profile_id': str(profile.id) if profile else None,
                'handle': profile.handle if profile else '',
                'display_name': profile.display_name if profile else ''
            }
        }, status=status.HTTP_200_OK)


class RevokeRegistrationView(APIView):
    """
    Instantly revoke an unconfirmed or unintended creator registration.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'

    def post(self, request, *args, **kwargs):
        """
        Validate revocation token and cancel creator registration.

        :param request: Public HTTP request containing revocation token.
        :return: JSON confirmation of account revocation.
        """
        serializer = RevokeRegistrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = revoke_creator_registration(
                token=serializer.validated_data['token']
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        return Response(result, status=status.HTTP_200_OK)


class PasswordChangeView(APIView):
    """
    Authenticated credential change endpoint.
    
    Verifies user's active current password before applying new credentials.
    """
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'

    def post(self, request, *args, **kwargs):
        """
        Change authenticated user password.
        
        :param request: Authenticated HTTP request containing current and new password.
        :return: JSON success confirmation.
        """
        serializer = PasswordChangeSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        user = request.user
        new_password = serializer.validated_data['new_password']
        user.set_password(new_password)
        user.save()

        record_audit_log(
            admin=user,
            action='CHANGE_PASSWORD',
            entity='User',
            entity_id=str(user.id),
            result='SUCCESS',
            reason="User successfully updated login password."
        )

        return Response({'detail': 'Password changed successfully.'}, status=status.HTTP_200_OK)


class MfaToggleView(APIView):
    """
    Two-step verification status toggle endpoint.
    
    Enables or disables multi-factor authentication for the authenticated account.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        """
        Toggle MFA status.
        
        :param request: Authenticated HTTP request.
        :return: JSON response with new mfa_enabled boolean flag.
        """
        user = request.user
        explicit_val = request.data.get('mfa_enabled')
        if explicit_val is not None:
            user.mfa_enabled = bool(explicit_val)
        else:
            user.mfa_enabled = not user.mfa_enabled
        user.save(update_fields=['mfa_enabled', 'updated_at'])

        record_audit_log(
            admin=user,
            action='TOGGLE_MFA',
            entity='User',
            entity_id=str(user.id),
            result='SUCCESS',
            reason=f"MFA toggled to {user.mfa_enabled}"
        )

        return Response({
            'mfa_enabled': user.mfa_enabled,
            'detail': f"Two-step verification {'enabled' if user.mfa_enabled else 'disabled'} successfully."
        }, status=status.HTTP_200_OK)


class MfaVerifyView(APIView):
    """
    Complete two-factor Email OTP login verification and return JWT access/refresh pair.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'

    def post(self, request, *args, **kwargs):
        """
        Verify 6-digit OTP challenge and issue SimpleJWT tokens.

        :param request: HTTP POST containing mfa_token and code.
        :return: 200 OK with access, refresh, and user payload, or 400 on failure.
        """
        from apps.accounts.api.v1.serializers import MfaVerifySerializer
        from apps.accounts.api.v1.services import verify_mfa_email_challenge
        from apps.accounts.models import UserRole

        serializer = MfaVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            verified = verify_mfa_email_challenge(
                mfa_token=serializer.validated_data['mfa_token'],
                code=serializer.validated_data['code'],
            )
        except ValidationError as err:
            detail = " ".join(err.messages) if hasattr(err, 'messages') else str(err)
            return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

        user = verified['user']
        refresh = CustomTokenObtainPairSerializer.get_token(user)
        is_staff_user = (
            user.role in [UserRole.STAFF, UserRole.SUPER_ADMIN]
            or user.is_staff
            or user.is_superuser
        )
        profile_id = None
        if user.role == UserRole.CREATOR and hasattr(user, 'creator_profile'):
            profile_id = str(user.creator_profile.id)
        elif user.role == UserRole.BUSINESS and hasattr(user, 'business_profile'):
            profile_id = str(user.business_profile.id)
        elif hasattr(user, 'staff_profile'):
            profile_id = str(user.staff_profile.id)

        record_audit_log(
            admin=user,
            action='MFA_VERIFY_LOGIN',
            entity='User',
            entity_id=str(user.id),
            request=request,
            result='SUCCESS',
            reason="Completed two-step Email OTP verification."
        )

        return Response({
            'refresh': str(refresh),
            'access': str(refresh.access_token),
            'user': {
                'id': str(user.id),
                'email': user.email,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'role': user.role,
                'is_staff': is_staff_user,
                'profile_id': profile_id,
                'mfa_enabled': bool(user.mfa_enabled),
            },
        }, status=status.HTTP_200_OK)


class LogoutView(APIView):
    """
    Authenticated logout endpoint that blacklists submitted JWT refresh tokens.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        """
        Blacklist the caller's refresh token so rotated sessions cannot be replayed.

        :param request: Authenticated HTTP POST optionally containing 'refresh'.
        :return: 200 OK logout confirmation.
        """
        raw_refresh = request.data.get('refresh')
        if raw_refresh:
            try:
                from rest_framework_simplejwt.tokens import RefreshToken
                RefreshToken(raw_refresh).blacklist()
            except Exception:
                pass
        return Response({'detail': 'Logged out successfully.'}, status=status.HTTP_200_OK)


class AccountDeleteView(APIView):
    """
    Permanent account deletion endpoint (Danger Zone).
    
    Requires password confirmation, marks records soft-deleted, and deactivates access.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        """
        Execute account deletion after password verification.
        
        :param request: Authenticated HTTP request containing confirmation password.
        :return: JSON confirmation of account deletion.
        """
        serializer = AccountDeleteSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        user = request.user
        # Soft-delete whichever tenant profile belongs to this user
        for attr in ('creator_profile', 'business_profile', 'staff_profile'):
            prof = getattr(user, attr, None)
            if prof and not getattr(prof, 'is_deleted', False):
                prof.soft_delete()

        # Revoke all outstanding JWT refresh tokens for this deleted account
        try:
            from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken
            for token in OutstandingToken.objects.filter(user=user):
                BlacklistedToken.objects.get_or_create(token=token)
        except Exception:
            pass

        user.is_active = False
        user.soft_delete()

        record_audit_log(
            admin=user,
            action='DELETE_ACCOUNT',
            entity='User',
            entity_id=str(user.id),
            result='SUCCESS',
            reason="Account permanently scheduled for deletion by user."
        )

        return Response({'detail': 'Account permanently deleted and deactivated.'}, status=status.HTTP_200_OK)


class PasswordResetRequestView(APIView):
    """
    Public password reset link request endpoint supporting Creator, Business, and Staff accounts.
    AllowAny justified for unauthenticated account recovery; strictly rate-limited via dedicated
    'password_reset' throttle scope and returns anti-enumeration responses.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'password_reset'

    def post(self, request, *args, **kwargs):
        """
        Initiate password reset workflow and dispatch single-use hashed token email.

        :param request: Public HTTP POST containing user email address.
        :return: 200 OK generic confirmation dictionary (never leaks account existence).
        """
        from apps.accounts.api.v1.serializers import PasswordResetRequestSerializer
        from apps.accounts.api.v1.services import request_password_reset
        from apps.common.ws_auth import get_request_origin

        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        client_ip = request.META.get('REMOTE_ADDR')

        result = request_password_reset(
            email=serializer.validated_data['email'],
            frontend_base_url=get_request_origin(request),
            requested_ip=client_ip or None,
            request=request,
        )
        return Response(result, status=status.HTTP_200_OK)


class PasswordResetVerifyView(APIView):
    """
    Public token pre-check endpoint validating whether a password reset URL is still usable.
    AllowAny justified so /reset-password UI renders valid vs expired states before user enters password;
    throttled via 'anon' scope so page reloads do not exhaust login/reset 'auth' budget.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'anon'

    def post(self, request, *args, **kwargs):
        """
        Validate password reset token expiration and redemption state.

        :param request: Public HTTP POST containing reset token string.
        :return: 200 OK if usable, or 400 Bad Request if expired/used/invalid.
        """
        from apps.accounts.api.v1.serializers import PasswordResetTokenVerifySerializer
        from apps.accounts.api.v1.services import validate_password_reset_token

        serializer = PasswordResetTokenVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = validate_password_reset_token(token=serializer.validated_data['token'])
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        return Response(result, status=status.HTTP_200_OK)


class PasswordResetConfirmView(APIView):
    """
    Public single-use password reset completion endpoint.
    AllowAny justified for unauthenticated recovery using short-lived SHA-256 hashed tokens;
    protected by ScopedRateThrottle ('auth') and atomic single-use token locking.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'

    def post(self, request, *args, **kwargs):
        """
        Validate single-use reset token, enforce password validators, and update password.

        :param request: Public HTTP POST containing token and new_password.
        :return: 200 OK on reset success or 400 Bad Request on validation/token failure.
        """
        from apps.accounts.api.v1.serializers import PasswordResetConfirmSerializer
        from apps.accounts.api.v1.services import confirm_password_reset

        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = confirm_password_reset(
                token=serializer.validated_data['token'],
                new_password=serializer.validated_data['new_password'],
                request=request,
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        return Response(result, status=status.HTTP_200_OK)


class AuthMeView(APIView):
    """
    Authenticated session identity endpoint returning role, display details, avatar, and profile summary.
    Enables Marketplace (8082) and portals to hydrate current user context cleanly without stale local data.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        """
        Return verified identity details for the logged-in user.

        :param request: Authenticated HTTP GET request.
        :return: 200 OK user summary JSON.
        """
        from apps.accounts.api.v1.services import get_authenticated_user_summary
        return Response(get_authenticated_user_summary(request.user), status=status.HTTP_200_OK)


class SSOTicketCreateView(APIView):
    """
    Issue a single-use, 60-second hashed SSO handoff ticket enabling seamless portal switching.
    Requires full JWT authentication on the source portal and enforces destination role boundaries.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'user'

    def post(self, request, *args, **kwargs):
        """
        Create short-lived SSO exchange ticket for target_portal and safe relative next_path.

        :param request: Authenticated HTTP POST with target_portal and optional next_path.
        :return: 200 OK {'redirect_url', 'target_portal', 'expires_in_seconds'} or 403/400 error.
        """
        from apps.accounts.api.v1.serializers import SSOTicketRequestSerializer
        from apps.accounts.api.v1.services import issue_cross_portal_sso_ticket
        from apps.common.ws_auth import get_request_origin

        serializer = SSOTicketRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = issue_cross_portal_sso_ticket(
                user=request.user,
                target_portal=serializer.validated_data['target_portal'],
                next_path=serializer.validated_data.get('next_path') or '/',
                frontend_base_url=get_request_origin(request),
                request=request,
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_403_FORBIDDEN)

        return Response(result, status=status.HTTP_200_OK)


class SSOTicketExchangeView(APIView):
    """
    Public single-use SSO handoff redemption endpoint exchanging a 60-second code for JWT credentials.
    AllowAny justified strictly for redeeming unguessable SHA-256-hashed one-time handoff codes;
    throttled under 'auth' scope and enforces atomic row locking + target_portal match.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth'

    def post(self, request, *args, **kwargs):
        """
        Redeem SSO handoff code atomically and issue SimpleJWT access/refresh tokens + user summary.

        :param request: HTTP POST containing one-time code and target_portal identifier.
        :return: 200 OK JWT pair + user metadata + safe next_path, or 400 Bad Request on invalid/expired code.
        """
        from apps.accounts.api.v1.serializers import SSOTicketExchangeSerializer
        from apps.accounts.api.v1.services import exchange_cross_portal_sso_ticket

        serializer = SSOTicketExchangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = exchange_cross_portal_sso_ticket(
                code=serializer.validated_data['code'],
                target_portal=serializer.validated_data['target_portal'],
                request=request,
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_400_BAD_REQUEST)

        return Response(result, status=status.HTTP_200_OK)


class SavedCreatorListView(APIView):
    """
    List all creator profiles bookmarked by the authenticated user.
    Strictly scoped to request.user with pagination cap matching marketplace shortlist drawer.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        """
        Retrieve authenticated user's persisted saved creator bookmarks.

        :param request: Authenticated HTTP GET request.
        :return: 200 OK JSON list under 'results'.
        """
        from apps.accounts.api.v1.services import list_saved_creators_summary
        results = list_saved_creators_summary(request.user)
        return Response({'results': results, 'count': len(results)}, status=status.HTTP_200_OK)


class SavedCreatorToggleView(APIView):
    """
    Toggle an authenticated creator bookmark atomically in SavedCreatorBookmark and
    mirror onto BusinessShortlist ('Saved Creators') for Business accounts.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        """
        Toggle creator bookmark state for request.user.

        :param request: Authenticated HTTP POST with creator_slug or creator_id.
        :return: 200 OK {'creator_id', 'creator_slug', 'is_saved'} or 400/404 error.
        """
        from apps.accounts.api.v1.serializers import SavedCreatorToggleSerializer
        from apps.accounts.api.v1.services import toggle_saved_creator_bookmark

        serializer = SavedCreatorToggleSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = toggle_saved_creator_bookmark(
                user=request.user,
                creator_slug=serializer.validated_data.get('creator_slug', ''),
                creator_id=str(serializer.validated_data.get('creator_id') or ''),
            )
        except ValidationError as err:
            err_msg = " ".join(err.messages) if hasattr(err, 'messages') else (err.message if hasattr(err, 'message') else str(err))
            return Response({'detail': err_msg}, status=status.HTTP_404_NOT_FOUND)

        return Response(result, status=status.HTTP_200_OK)



