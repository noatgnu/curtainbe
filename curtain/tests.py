from django.test import TestCase
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.signing import TimestampSigner
from django.urls import reverse
from django.test import override_settings
from django.core.management import call_command
from django.contrib.admin.sites import AdminSite
from rest_framework.test import APIClient
from rest_framework import status
from unittest.mock import patch, MagicMock
from datetime import timedelta
from django.utils import timezone
from curtain.models import ExtraProperties, SocialPlatform, UserPublicKey, Curtain, CurtainCollection, DataCite, LastAccess, \
    DataFilterList, KinaseLibraryModel, UserAPIKey, DataAESEncryptionFactors, PermanentLinkRequest, CurtainAccessToken
from curtain.admin import DataCiteAdmin, CurtainAdmin, _csv_safe
from curtain.datacite_form import clean_datacite_form_data, DEFAULT_PUBLISHER, DEFAULT_TYPES
from curtainbe import settings


class ExtraPropertiesModelTest(TestCase):
    
    def setUp(self):
        """Set up test data."""
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.social_platform = SocialPlatform.objects.create(name='Twitter')
        self.public_key = UserPublicKey.objects.create(
            user=self.user,
            public_key=b'test_public_key_data'
        )

    def test_create_extra_properties_with_defaults(self):
        """Test creating ExtraProperties with default values."""
        extra_props = ExtraProperties.objects.create(user=self.user)
        
        self.assertEqual(extra_props.user, self.user)
        self.assertEqual(extra_props.curtain_link_limits, settings.CURTAIN_DEFAULT_USER_LINK_LIMIT)
        self.assertIsNone(extra_props.social_platform)
        self.assertFalse(extra_props.curtain_link_limit_exceed)
        self.assertEqual(extra_props.curtain_post, settings.CURTAIN_DEFAULT_USER_CAN_POST)
        self.assertIsNone(extra_props.default_public_key)

    def test_create_extra_properties_with_custom_values(self):
        """Test creating ExtraProperties with custom values."""
        extra_props = ExtraProperties.objects.create(
            user=self.user,
            curtain_link_limits=10,
            social_platform=self.social_platform,
            curtain_link_limit_exceed=True,
            curtain_post=False,
            default_public_key=self.public_key
        )
        
        self.assertEqual(extra_props.user, self.user)
        self.assertEqual(extra_props.curtain_link_limits, 10)
        self.assertEqual(extra_props.social_platform, self.social_platform)
        self.assertTrue(extra_props.curtain_link_limit_exceed)
        self.assertFalse(extra_props.curtain_post)
        self.assertEqual(extra_props.default_public_key, self.public_key)

    def test_one_to_one_relationship_with_user(self):
        """Test that ExtraProperties has a OneToOne relationship with User."""
        extra_props = ExtraProperties.objects.create(user=self.user)
        
        # Verify the relationship
        self.assertEqual(self.user.extraproperties, extra_props)
        
        # Verify that creating another ExtraProperties for the same user raises IntegrityError
        with self.assertRaises(IntegrityError):
            ExtraProperties.objects.create(user=self.user)

    def test_user_deletion_cascades(self):
        """Test that deleting a user deletes the associated ExtraProperties."""
        extra_props = ExtraProperties.objects.create(user=self.user)
        extra_props_id = extra_props.pk
        
        # Delete the user
        self.user.delete()
        
        # Verify ExtraProperties is also deleted
        with self.assertRaises(ExtraProperties.DoesNotExist):
            ExtraProperties.objects.get(pk=extra_props_id)

    def test_social_platform_set_null_on_delete(self):
        """Test that deleting a social platform sets the field to null."""
        extra_props = ExtraProperties.objects.create(
            user=self.user,
            social_platform=self.social_platform
        )
        
        # Delete the social platform
        self.social_platform.delete()
        
        # Refresh from database and verify social_platform is null
        extra_props.refresh_from_db()
        self.assertIsNone(extra_props.social_platform)

    def test_default_public_key_set_null_on_delete(self):
        """Test that deleting a public key sets the field to null."""
        extra_props = ExtraProperties.objects.create(
            user=self.user,
            default_public_key=self.public_key
        )
        
        # Delete the public key
        self.public_key.delete()
        
        # Refresh from database and verify default_public_key is null
        extra_props.refresh_from_db()
        self.assertIsNone(extra_props.default_public_key)

    def test_user_as_primary_key(self):
        """Test that user field serves as the primary key."""
        extra_props = ExtraProperties.objects.create(user=self.user)
        
        # The primary key should be the user's pk
        self.assertEqual(extra_props.pk, self.user.pk)

    def test_field_defaults_match_settings(self):
        """Test that field defaults match the values from settings."""
        extra_props = ExtraProperties.objects.create(user=self.user)
        
        self.assertEqual(extra_props.curtain_link_limits, settings.CURTAIN_DEFAULT_USER_LINK_LIMIT)
        self.assertEqual(extra_props.curtain_post, settings.CURTAIN_DEFAULT_USER_CAN_POST)

    def test_boolean_fields_default_values(self):
        """Test boolean fields have correct default values."""
        extra_props = ExtraProperties.objects.create(user=self.user)
        
        self.assertFalse(extra_props.curtain_link_limit_exceed)
        self.assertEqual(extra_props.curtain_post, settings.CURTAIN_DEFAULT_USER_CAN_POST)

    def test_nullable_fields_can_be_none(self):
        """Test that nullable fields can be set to None."""
        extra_props = ExtraProperties.objects.create(
            user=self.user,
            social_platform=None,
            default_public_key=None
        )
        
        self.assertIsNone(extra_props.social_platform)
        self.assertIsNone(extra_props.default_public_key)


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class DataCiteViewSetsTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username='testuser',
            email='test@example.com',
            password='testpass123'
        )
        self.client.force_authenticate(user=self.user)
        
        # Create curtains
        self.main_file = SimpleUploadedFile("main.txt", b"main session content")
        self.alt_file = SimpleUploadedFile("alt.txt", b"alternative session content")
        
        self.main_curtain = Curtain.objects.create(
            name="Main Session",
            description="Main session description",
            file=self.main_file,
            enable=True
        )
        self.main_curtain.owners.add(self.user)
        
        self.alt_curtain = Curtain.objects.create(
            name="Alternative Session",
            description="Alternative session description",
            file=self.alt_file,
            enable=True
        )
        self.alt_curtain.owners.add(self.user)
        
        # Create collection
        self.collection = CurtainCollection.objects.create(
            name="Test Collection",
            description="Collection description",
            owner=self.user,
            enable=True
        )
        self.collection.curtains.add(self.main_curtain, self.alt_curtain)

    @patch('curtain.view_sets.DataCiteRESTClient')
    @patch('curtain.view_sets.schema45')
    def test_create_datacite_without_collection_id_does_not_attach_collection(self, mock_schema, mock_client_class):
        # Setup mocks
        mock_schema.validate.return_value = True
        mock_client = MagicMock()
        mock_client.draft_doi.return_value = "10.5072/test-doi-suffix"
        mock_client_class.return_value = mock_client
        
        # Generate token
        signer = TimestampSigner()
        token = signer.sign("test-doi-suffix")
        
        # Post payload
        payload = {
            "contact_email": "test@example.com",
            "pii_statement": "No PII is present in this data.",
            "token": token,
            "linkID": str(self.main_curtain.link_id),
            "form": {
                "titles": [{"title": "My Dataset"}],
                "suffix": "test-doi-suffix"
            }
        }
        
        url = reverse('datacite-list')
        response = self.client.post(url, payload, format='json')
        
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIsNone(response.data["collection"])
        
        datacite_obj = DataCite.objects.get(id=response.data["id"])
        self.assertIsNone(datacite_obj.collection)
        
        alternate_ids = datacite_obj.form_data["alternateIdentifiers"]
        alternate_id_types = [item["alternateIdentifierType"] for item in alternate_ids]
        
        self.assertIn("Direct data access URL", alternate_id_types)
        self.assertNotIn("Curtain Alternative Session Data", alternate_id_types)
        self.assertNotIn("Curtain Collection Metadata", alternate_id_types)

    @patch('curtain.view_sets.DataCiteRESTClient')
    @patch('curtain.view_sets.schema45')
    def test_create_datacite_with_explicit_collection_id(self, mock_schema, mock_client_class):
        # Setup mocks
        mock_schema.validate.return_value = True
        mock_client = MagicMock()
        mock_client.draft_doi.return_value = "10.5072/test-doi-suffix-explicit"
        mock_client_class.return_value = mock_client
        
        # Generate token
        signer = TimestampSigner()
        token = signer.sign("test-doi-suffix-explicit")
        
        # Post payload with explicit collection_id
        payload = {
            "contact_email": "test@example.com",
            "pii_statement": "No PII is present in this data.",
            "token": token,
            "linkID": str(self.main_curtain.link_id),
            "collection_id": self.collection.id,
            "form": {
                "titles": [{"title": "My Explicit Dataset"}],
                "suffix": "test-doi-suffix-explicit"
            }
        }
        
        url = reverse('datacite-list')
        response = self.client.post(url, payload, format='json')
        
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["collection"], self.collection.id)
        
        datacite_obj = DataCite.objects.get(id=response.data["id"])
        self.assertEqual(datacite_obj.collection, self.collection)

    def test_rebuild_datacite_files_command(self):
        # Create a DataCite object initially without files or form_data alternateIdentifiers
        datacite_obj = DataCite.objects.create(
            user=self.user,
            curtain=self.main_curtain,
            title="Old Title",
            contact_email="test@example.com",
            pii_statement="None"
        )
        
        # Verify it has no local_file or alternate identifiers initially
        self.assertFalse(bool(datacite_obj.local_file))
        self.assertFalse(datacite_obj.form_data)
        
        # Call the management command to rebuild files for this DataCite object
        call_command('rebuild_datacite_files', datacite_obj.id)
        
        # Refresh from db and verify files and alternate identifiers have been rebuilt successfully
        datacite_obj.refresh_from_db()
        self.assertIsNone(datacite_obj.collection)
        self.assertTrue(bool(datacite_obj.local_file))
        self.assertEqual(datacite_obj.local_file.read(), b"main session content")
        
        alternate_ids = datacite_obj.form_data["alternateIdentifiers"]
        alternate_id_types = [item["alternateIdentifierType"] for item in alternate_ids]
        
        self.assertIn("Direct data access URL", alternate_id_types)
        self.assertNotIn("Curtain Alternative Session Data", alternate_id_types)
        self.assertNotIn("Curtain Collection Metadata", alternate_id_types)

    def test_rebuild_datacite_files_admin_action(self):
        # Instantiate model admin
        admin_instance = DataCiteAdmin(model=DataCite, admin_site=AdminSite())
        
        datacite_obj = DataCite.objects.create(
            user=self.user,
            curtain=self.main_curtain,
            collection=self.collection,
            title="Admin Old Title",
            contact_email="test@example.com",
            pii_statement="None"
        )
        
        mock_request = MagicMock()
        mock_request.build_absolute_uri.side_effect = lambda path: f"http://testserver{path}"
        mock_queryset = DataCite.objects.filter(id=datacite_obj.id)
        
        # Run action
        admin_instance.rebuild_datacite_files(mock_request, mock_queryset)
        
        # Verify
        datacite_obj.refresh_from_db()
        self.assertTrue(bool(datacite_obj.local_file))
        self.assertEqual(datacite_obj.local_file.read(), b"main session content")

    def test_rebuild_local_files_manually_assigned(self):
        # Create a DataCite object initially without collection
        datacite_obj = DataCite.objects.create(
            user=self.user,
            curtain=self.main_curtain,
            title="Manual Test Title",
            contact_email="test@example.com",
            pii_statement="None"
        )
        
        # Manually assign collection
        datacite_obj.collection = self.collection
        datacite_obj.save()
        
        # Verify it has no local_file or alternate identifiers initially
        self.assertFalse(bool(datacite_obj.local_file))
        
        # Run rebuild
        datacite_obj.rebuild_local_files(update_doi_api=False)
        
        # Verify files and alternate identifiers have been rebuilt successfully
        datacite_obj.refresh_from_db()
        self.assertTrue(bool(datacite_obj.local_file))
        
        alternate_ids = datacite_obj.form_data["alternateIdentifiers"]
        alternate_id_types = [item["alternateIdentifierType"] for item in alternate_ids]
        
        self.assertIn("Curtain Main Session Data", alternate_id_types)
        self.assertIn("Curtain Alternative Session Data", alternate_id_types)
        self.assertIn("Curtain Collection Metadata", alternate_id_types)

    def test_rebuild_after_removing_collection_drops_collection_identifiers(self):
        datacite_obj = DataCite.objects.create(
            user=self.user,
            curtain=self.main_curtain,
            collection=self.collection,
            title="Remove Collection Title",
            contact_email="test@example.com",
            pii_statement="None"
        )
        datacite_obj.rebuild_local_files(update_doi_api=False)

        datacite_obj.collection = None
        datacite_obj.save()
        datacite_obj.rebuild_local_files(update_doi_api=False)

        datacite_obj.refresh_from_db()
        self.assertIsNone(datacite_obj.collection)
        alternate_id_types = [item["alternateIdentifierType"] for item in datacite_obj.form_data["alternateIdentifiers"]]
        self.assertEqual(alternate_id_types, ["Direct data access URL"])


class CleanDataCiteFormDataTest(TestCase):

    def test_restores_wiped_publisher_and_types(self):
        cleaned = clean_datacite_form_data({"publisher": "", "types": "", "publicationYear": "2026"})
        self.assertEqual(cleaned["publisher"], DEFAULT_PUBLISHER)
        self.assertEqual(cleaned["types"], DEFAULT_TYPES)
        self.assertEqual(cleaned["publicationYear"], "2026")

    def test_parses_json_string_publisher_and_types(self):
        publisher = {"name": "Other Publisher"}
        types = {"resourceTypeGeneral": "Collection", "resourceType": "x"}
        cleaned = clean_datacite_form_data({"publisher": '{"name": "Other Publisher"}', "types": '{"resourceTypeGeneral": "Collection", "resourceType": "x"}'})
        self.assertEqual(cleaned["publisher"], publisher)
        self.assertEqual(cleaned["types"], types)

    def test_keeps_valid_publisher_and_types(self):
        publisher = {"name": "Other Publisher"}
        types = {"resourceTypeGeneral": "Collection", "resourceType": "x"}
        cleaned = clean_datacite_form_data({"publisher": dict(publisher), "types": dict(types), "publicationYear": "2024"})
        self.assertEqual(cleaned["publisher"], publisher)
        self.assertEqual(cleaned["types"], types)
        self.assertEqual(cleaned["publicationYear"], "2024")

    def test_fixes_empty_description_type_and_drops_empty_descriptions(self):
        cleaned = clean_datacite_form_data({"descriptions": [
            {"description": "text", "descriptionType": ""},
            {"description": "methods", "descriptionType": "Methods"},
            {"description": "", "descriptionType": "Abstract"},
        ]})
        self.assertEqual(cleaned["descriptions"], [
            {"description": "text", "descriptionType": "Other"},
            {"description": "methods", "descriptionType": "Methods"},
        ])

@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class CurtainExpiryVisibilityTest(TestCase):

    def setUp(self):
        self.client = APIClient()

    def _create_curtain(self, expiry_days, last_access_days_ago, permanent=False):
        curtain = Curtain.objects.create(
            name="Expiry Session",
            file=SimpleUploadedFile("expiry.txt", b"content"),
            enable=True,
            permanent=permanent,
            expiry_duration=timedelta(days=expiry_days)
        )
        access = LastAccess.objects.create(curtain=curtain)
        LastAccess.objects.filter(pk=access.pk).update(last_access=timezone.now() - timedelta(days=last_access_days_ago))
        return curtain

    def _get(self, curtain):
        return self.client.get(reverse('curtain-detail', kwargs={'link_id': curtain.link_id}))

    def test_six_month_session_visible_after_ninety_days(self):
        curtain = self._create_curtain(expiry_days=180, last_access_days_ago=120)
        self.assertFalse(curtain.is_expired)
        self.assertEqual(self._get(curtain).status_code, status.HTTP_200_OK)

    def test_three_month_session_hidden_after_expiry(self):
        curtain = self._create_curtain(expiry_days=90, last_access_days_ago=120)
        self.assertTrue(curtain.is_expired)
        self.assertEqual(self._get(curtain).status_code, status.HTTP_404_NOT_FOUND)

    def test_permanent_session_always_visible(self):
        curtain = self._create_curtain(expiry_days=90, last_access_days_ago=400, permanent=True)
        self.assertEqual(self._get(curtain).status_code, status.HTTP_200_OK)


@override_settings(
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    CURTAIN_ALLOW_NON_STAFF_DELETE=False,
    CURTAIN_ALLOW_NON_USER_POST=False,
    CURTAIN_ALLOW_USER_SET_PERMANENT=False,
)
class SecurityRegressionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.owner = User.objects.create_user(username='owner', password='StrongPassword123!')
        ExtraProperties.objects.create(user=self.owner)
        self.other = User.objects.create_user(username='other', password='StrongPassword123!')
        ExtraProperties.objects.create(user=self.other)
        self.staff = User.objects.create_user(username='staff', password='StrongPassword123!', is_staff=True)
        ExtraProperties.objects.create(user=self.staff)

        self.private_curtain = Curtain.objects.create(
            name='Private Session',
            description='secret',
            file=SimpleUploadedFile('private.json', b'{"secret": true}'),
            enable=False,
            permanent=False,
            encrypted=True,
        )
        self.private_curtain.owners.add(self.owner)
        DataAESEncryptionFactors.objects.create(
            curtain=self.private_curtain,
            encrypted_decryption_key='enc-key',
            encrypted_iv='enc-iv',
        )

        self.public_curtain = Curtain.objects.create(
            name='Public Session',
            description='public',
            file=SimpleUploadedFile('public.json', b'{"public": true}'),
            enable=True,
            permanent=False,
        )
        self.public_curtain.owners.add(self.owner)

    # --- 1. UserViewSet privilege escalation & enumeration ---

    def test_user_cannot_escalate_to_staff_or_enumerate_users(self):
        self.client.force_authenticate(user=self.other)

        res_patch = self.client.patch(
            reverse('user-detail', kwargs={'pk': self.other.pk}),
            {'is_staff': True},
            format='json',
        )
        self.assertEqual(res_patch.status_code, status.HTTP_403_FORBIDDEN)
        self.other.refresh_from_db()
        self.assertFalse(self.other.is_staff)

        res_list = self.client.get(reverse('user-list'))
        self.assertEqual(res_list.status_code, status.HTTP_200_OK)
        usernames = [u['username'] for u in res_list.data['results']]
        self.assertEqual(usernames, ['other'])

        res_del = self.client.delete(reverse('user-detail', kwargs={'pk': self.staff.pk}))
        self.assertEqual(res_del.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(User.objects.filter(pk=self.staff.pk).exists())

    # --- 2. CurtainViewSet permission bypasses ---

    def test_private_curtain_blocked_for_anon_and_non_owners(self):
        # Anonymous list hides private curtains
        res_list = self.client.get(reverse('curtain-list'))
        self.assertEqual(res_list.status_code, status.HTTP_200_OK)
        link_ids = [item['link_id'] for item in res_list.data['results']]
        self.assertNotIn(str(self.private_curtain.link_id), link_ids)
        self.assertIn(str(self.public_curtain.link_id), link_ids)

        # Anonymous retrieve / download / encryption factors / get_owners / delete all blocked
        detail_url = reverse('curtain-detail', kwargs={'link_id': self.private_curtain.link_id})
        download_url = f'/curtain/{self.private_curtain.link_id}/download/token=/'
        get_ef_url = reverse('curtain-get-encryption-factors', kwargs={'link_id': self.private_curtain.link_id})
        set_ef_url = reverse('curtain-set-encryption-factors', kwargs={'link_id': self.private_curtain.link_id})
        owners_url = reverse('curtain-get-owners', kwargs={'link_id': self.private_curtain.link_id})

        for client_user in (None, self.other):
            self.client.force_authenticate(user=client_user)
            self.assertIn(self.client.get(detail_url).status_code, (401, 403))
            self.assertIn(self.client.get(download_url).status_code, (401, 403))
            self.assertIn(self.client.get(get_ef_url).status_code, (401, 403))
            self.assertIn(
                self.client.post(set_ef_url, {'encryption_key': 'k', 'encryption_iv': 'iv'}, format='json').status_code,
                (401, 403),
            )
            self.assertIn(self.client.get(owners_url).status_code, (401, 403))
            self.assertIn(self.client.delete(detail_url).status_code, (401, 403))
            self.assertTrue(Curtain.objects.filter(pk=self.private_curtain.pk).exists())

    def test_private_curtain_accessible_to_owner_and_valid_share_token(self):
        self.client.force_authenticate(user=self.owner)
        token_res = self.client.post(
            reverse('curtain-generate-token', kwargs={'link_id': self.private_curtain.link_id}),
            {'lifetime': 7},
            format='json',
        )
        self.assertEqual(token_res.status_code, status.HTTP_200_OK)
        share_token = token_res.data['token']

        # Anonymous user with valid share token can download private curtain
        self.client.force_authenticate(user=None)
        dl_res = self.client.get(f'/curtain/{self.private_curtain.link_id}/download/token={share_token}/')
        self.assertEqual(dl_res.status_code, status.HTTP_200_OK)
        import json
        body = json.loads(b''.join(dl_res.streaming_content))
        self.assertEqual(body, {'secret': True})

        # Share token cannot be used to overwrite encryption factors
        set_ef_url = reverse('curtain-set-encryption-factors', kwargs={'link_id': self.private_curtain.link_id})
        ef_res = self.client.post(
            set_ef_url,
            {'encryption_key': 'hijack', 'encryption_iv': 'hijack'},
            format='json',
            HTTP_X_CURTAIN_TOKEN=share_token,
        )
        self.assertIn(ef_res.status_code, (401, 403))

    def test_curtain_create_enforces_non_user_post_and_permanent_default(self):
        # Anonymous POST denied when CURTAIN_ALLOW_NON_USER_POST=False
        res_anon = self.client.post(
            reverse('curtain-list'),
            {'file': SimpleUploadedFile('a.json', b'{}'), 'description': 'anon'},
            format='multipart',
        )
        self.assertIn(res_anon.status_code, (401, 403))

        # Authenticated non-staff omitting permanent gets permanent=False
        self.client.force_authenticate(user=self.owner)
        res_create = self.client.post(
            reverse('curtain-list'),
            {'file': SimpleUploadedFile('b.json', b'{}'), 'description': 'auth'},
            format='multipart',
        )
        self.assertEqual(res_create.status_code, status.HTTP_200_OK)
        self.assertFalse(res_create.data['permanent'])

        # Explicitly requesting permanent=True is rejected for non-staff
        res_perm = self.client.post(
            reverse('curtain-list'),
            {'file': SimpleUploadedFile('c.json', b'{}'), 'permanent': 'True'},
            format='multipart',
        )
        self.assertEqual(res_perm.status_code, status.HTTP_403_FORBIDDEN)

    def test_add_owner_rejects_xss_username_and_accepts_orcid(self):
        self.client.force_authenticate(user=self.owner)
        url = reverse('curtain-add-owner', kwargs={'link_id': self.private_curtain.link_id})

        bad = self.client.patch(url, {'username': '<img src=x onerror=alert(1)>'}, format='json')
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

        good = self.client.patch(url, {'username': '0000-0001-2345-6789'}, format='json')
        self.assertEqual(good.status_code, status.HTTP_204_NO_CONTENT)
        created = User.objects.get(username='0000-0001-2345-6789')
        self.assertFalse(created.has_usable_password())

    # --- 3. DataFilterList & KinaseLibrary authorization ---

    def test_default_data_filter_and_kinase_library_protected(self):
        default_filter = DataFilterList.objects.create(name='Global', category='Default', data='A\nB', default=True)
        kinase = KinaseLibraryModel.objects.create(entry='P12345', position=10, residue='S', data='{}')

        for client_user in (None, self.other):
            self.client.force_authenticate(user=client_user)
            del_filter = self.client.delete(reverse('datafilterlist-detail', kwargs={'pk': default_filter.pk}))
            self.assertIn(del_filter.status_code, (401, 403))
            del_kinase = self.client.delete(reverse('kinaselibrarymodel-detail', kwargs={'pk': kinase.pk}))
            self.assertIn(del_kinase.status_code, (401, 403))

        self.assertTrue(DataFilterList.objects.filter(pk=default_filter.pk).exists())
        self.assertTrue(KinaseLibraryModel.objects.filter(pk=kinase.pk).exists())

    # --- 4. SSRF protection ---

    @patch('curtain.views.requests.get')
    def test_interactome_atlas_proxy_blocks_ssrf(self, mock_get):
        url = reverse('interactome_atlas_proxy')
        for malicious in (
            'http://169.254.169.254/latest/meta-data/',
            'HTTP://captain-captain:3000/api/v2/user',
            'https://evil.example.com/interactome-atlas.org',
            'https://interactome-atlas.org@evil.example.com/data',
            'file:///etc/passwd',
        ):
            res = self.client.post(url, {'link': malicious}, format='json')
            self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST, f'Failed to block {malicious}')
        mock_get.assert_not_called()

        mock_resp = MagicMock()
        mock_resp.json.return_value = {'ok': True}
        mock_get.return_value = mock_resp
        ok = self.client.post(url, {'link': 'http://www.interactome-atlas.org/api/v1/test?a=1'}, format='json')
        self.assertEqual(ok.status_code, status.HTTP_200_OK)
        mock_get.assert_called_once_with(
            'https://interactome-atlas.org/api/v1/test?a=1',
            timeout=15,
            allow_redirects=False,
        )

    @patch('curtain.view_sets.requests.get')
    def test_proxy_orcid_rejects_invalid_orcid(self, mock_get):
        self.client.force_authenticate(user=self.owner)
        res = self.client.get(reverse('datacite-proxy-orcid'), {'orcid': '../../admin'})
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        mock_get.assert_not_called()

    # --- 5. Collection mass-assignment & draft DataCite file leaks ---

    def test_collection_cannot_attach_foreign_curtain_via_patch_and_hides_private_ids(self):
        other_col = CurtainCollection.objects.create(name='Other Col', owner=self.other, enable=True)
        self.client.force_authenticate(user=self.other)
        self.client.patch(
            reverse('curtaincollection-detail', kwargs={'pk': other_col.pk}),
            {'curtains': [self.private_curtain.pk]},
            format='json',
        )
        other_col.refresh_from_db()
        self.assertEqual(other_col.curtains.count(), 0)

        owner_col = CurtainCollection.objects.create(name='Owner Col', owner=self.owner, enable=True)
        owner_col.curtains.add(self.private_curtain, self.public_curtain)
        self.client.force_authenticate(user=None)
        res = self.client.get(reverse('curtaincollection-detail', kwargs={'pk': owner_col.pk}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data['curtains'], [self.public_curtain.pk])

        # Disabled collection curtains endpoint returns 404 to non-owners
        owner_col.enable = False
        owner_col.save()
        res_curtains = self.client.get(reverse('curtaincollection-curtains', kwargs={'pk': owner_col.pk}))
        self.assertEqual(res_curtains.status_code, status.HTTP_404_NOT_FOUND)

    @patch('curtain.view_sets.DataCiteRESTClient')
    @patch('curtain.view_sets.schema45')
    def test_datacite_enforces_token_suffix_collection_ownership_and_draft_file_privacy(self, mock_schema, mock_client_cls):
        mock_schema.validate.return_value = True
        owner_col = CurtainCollection.objects.create(name='Private Col', owner=self.owner, enable=False)
        owner_col.curtains.add(self.private_curtain)

        other_curtain = Curtain.objects.create(
            name='Other Curtain',
            description='desc',
            file=SimpleUploadedFile('other.json', b'{"x": 1}'),
            enable=True,
        )
        other_curtain.owners.add(self.other)

        self.client.force_authenticate(user=self.other)
        signer = TimestampSigner()
        # Mismatched suffix rejected
        bad_suffix = self.client.post(
            reverse('datacite-list'),
            {
                'contact_email': 'a@b.com',
                'pii_statement': 'none',
                'token': signer.sign('suffix-a'),
                'linkID': str(other_curtain.link_id),
                'form': {'titles': [{'title': 'T'}], 'suffix': 'suffix-b'},
            },
            format='json',
        )
        self.assertEqual(bad_suffix.status_code, status.HTTP_400_BAD_REQUEST)

        # Foreign collection rejected with 403
        foreign_col = self.client.post(
            reverse('datacite-list'),
            {
                'contact_email': 'a@b.com',
                'pii_statement': 'none',
                'token': signer.sign('suffix-c'),
                'linkID': str(other_curtain.link_id),
                'collection_id': owner_col.id,
                'form': {'titles': [{'title': 'T'}], 'suffix': 'suffix-c'},
            },
            format='json',
        )
        self.assertEqual(foreign_col.status_code, status.HTTP_403_FORBIDDEN)

        # Draft DataCite local_file cannot be fetched by anonymous or non-owners
        draft_dc = DataCite.objects.create(
            user=self.owner,
            curtain=self.private_curtain,
            status='draft',
            title='Draft',
        )
        draft_dc.rebuild_local_files(update_doi_api=False)
        file_url = reverse('datacite_file', kwargs={'datacite_id': draft_dc.id})

        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(file_url).status_code, status.HTTP_404_NOT_FOUND)
        self.client.force_authenticate(user=self.other)
        self.assertEqual(self.client.get(file_url).status_code, status.HTTP_404_NOT_FOUND)
        self.client.force_authenticate(user=self.owner)
        self.assertEqual(self.client.get(file_url).status_code, status.HTTP_200_OK)

        # Once published, anonymous access is allowed
        draft_dc.status = 'published'
        draft_dc.save()
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(file_url).status_code, status.HTTP_200_OK)

    # --- 6. PermanentLinkRequest status forging & ownership ---

    def test_permanent_link_request_cannot_forge_status_or_target_foreign_curtain(self):
        self.client.force_authenticate(user=self.other)
        foreign = self.client.post(
            reverse('permanentlinkrequest-list'),
            {'curtain': self.private_curtain.pk, 'request_type': 'permanent', 'status': 'approved'},
            format='json',
        )
        self.assertEqual(foreign.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(user=self.owner)
        own = self.client.post(
            reverse('permanentlinkrequest-list'),
            {
                'curtain': self.private_curtain.pk,
                'request_type': 'permanent',
                'status': 'approved',
                'admin_notes': 'forged',
            },
            format='json',
        )
        self.assertEqual(own.status_code, status.HTTP_201_CREATED)
        req_obj = PermanentLinkRequest.objects.get(pk=own.data['id'])
        self.assertEqual(req_obj.status, 'pending')
        self.assertIsNone(req_obj.admin_notes)

    # --- 7. API Key auth errors & scope enforcement ---

    def test_api_key_invalid_returns_auth_error_and_readonly_key_blocks_writes(self):
        # Invalid key returns 401/403 (never 500)
        res_bad = self.client.get(reverse('curtain-list'), HTTP_X_API_KEY='invalid.keyvalue')
        self.assertIn(res_bad.status_code, (401, 403))

        # Read-only API key can GET, cannot POST/PATCH/DELETE
        _, raw_key = UserAPIKey.objects.create_key(
            name='ro-key',
            user=self.owner,
            can_read=True,
            can_create=False,
            can_update=False,
            can_delete=False,
        )
        res_get = self.client.get(
            reverse('curtain-detail', kwargs={'link_id': self.private_curtain.link_id}),
            HTTP_X_API_KEY=raw_key,
        )
        self.assertEqual(res_get.status_code, status.HTTP_200_OK)

        res_post = self.client.post(
            reverse('curtain-list'),
            {'file': SimpleUploadedFile('k.json', b'{}')},
            format='multipart',
            HTTP_X_API_KEY=raw_key,
        )
        self.assertEqual(res_post.status_code, status.HTTP_403_FORBIDDEN)

        res_patch = self.client.patch(
            reverse('curtain-detail', kwargs={'link_id': self.private_curtain.link_id}),
            {'description': 'mutated'},
            format='json',
            HTTP_X_API_KEY=raw_key,
        )
        self.assertEqual(res_patch.status_code, status.HTTP_403_FORBIDDEN)

    # --- 8. ORCID inactive user, Logout cross-user blacklist, JobResultView privacy ---

    @patch('curtain.views.requests.post')
    def test_orcid_blocks_inactive_user(self, mock_post):
        inactive = User.objects.create_user(username='0000-0002-1111-2222', password='x', is_active=False)
        mock_resp = MagicMock()
        mock_resp.json.return_value = {'orcid': inactive.username}
        mock_post.return_value = mock_resp

        res = self.client.post(
            reverse('orcid_login'),
            {'auth_token': 'code123', 'redirect_uri': 'http://localhost:4200/'},
            format='json',
        )
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_logout_blocks_blacklisting_another_users_refresh_token(self):
        from rest_framework_simplejwt.tokens import RefreshToken
        owner_refresh = str(RefreshToken.for_user(self.owner))
        self.client.force_authenticate(user=self.other)
        res = self.client.post(reverse('auth_logout'), {'refresh_token': owner_refresh}, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    @patch('curtain.views.django_rq.get_connection')
    @patch('curtain.views.Job.fetch')
    def test_job_result_blocks_unauthorized_access_to_private_job(self, mock_fetch, mock_conn):
        mock_job = MagicMock()
        mock_job.meta = {'has_private': True, 'user_id': self.owner.id}
        mock_job.get_status.return_value = 'finished'
        mock_job.result = {'secret': 'data'}
        mock_fetch.return_value = mock_job

        url = reverse('job_result', kwargs={'job_id': 'job-123'})
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(user=self.other)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(user=self.owner)
        res_owner = self.client.get(url)
        self.assertEqual(res_owner.status_code, status.HTTP_200_OK)
        self.assertEqual(res_owner.data, {'secret': 'data'})

    # --- 9. Medium/Low: Django Admin XSS, GET CSRF, Permissions, CSV Injection ---

    def test_admin_owner_list_escapes_html_xss(self):
        xss_user = User.objects.create_user(username='<img src=x onerror=alert(1)>', password='x')
        self.private_curtain.owners.add(xss_user)
        curtain_admin = CurtainAdmin(model=Curtain, admin_site=AdminSite())
        rendered = curtain_admin.owner_list(self.private_curtain)
        self.assertNotIn('<img', rendered)
        self.assertIn('&lt;img', rendered)

    def test_admin_quick_action_requires_post_and_change_permission(self):
        # Staff without change_curtain permission
        self.client.force_login(self.staff)
        quick_url = reverse('admin:curtain_curtain_quick_action')

        # GET must be rejected with 405 Method Not Allowed (prevents GET CSRF)
        res_get = self.client.get(f'{quick_url}?id={self.private_curtain.pk}&action=enable')
        self.assertEqual(res_get.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.private_curtain.refresh_from_db()
        self.assertFalse(self.private_curtain.enable)

        # POST without curtain.change_curtain permission rejected with 403
        res_post_no_perm = self.client.post(f'{quick_url}?id={self.private_curtain.pk}&action=enable')
        self.assertEqual(res_post_no_perm.status_code, status.HTTP_403_FORBIDDEN)
        self.private_curtain.refresh_from_db()
        self.assertFalse(self.private_curtain.enable)

        # Superuser POST succeeds
        superuser = User.objects.create_superuser(username='rootadmin', email='r@example.com', password='StrongPassword123!')
        self.client.force_login(superuser)
        res_post_ok = self.client.post(f'{quick_url}?id={self.private_curtain.pk}&action=enable')
        self.assertEqual(res_post_ok.status_code, status.HTTP_302_FOUND)
        self.private_curtain.refresh_from_db()
        self.assertTrue(self.private_curtain.enable)

    def test_admin_maintenance_and_purge_require_delete_permission(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('admin:curtain_curtain_maintenance')).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(reverse('admin:curtain_lastaccess_purge')).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(reverse('admin:request_request_purge')).status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_csv_export_neutralizes_formula_injection(self):
        self.assertEqual(_csv_safe('=CMD|" /C calc"!A0'), "'=CMD|\" /C calc\"!A0")
        self.assertEqual(_csv_safe('+1+1'), "'+1+1")
        self.assertEqual(_csv_safe('-2+3'), "'-2+3")
        self.assertEqual(_csv_safe('@SUM(A1:A2)'), "'@SUM(A1:A2)")
        self.assertEqual(_csv_safe('Normal Title'), 'Normal Title')

    # --- 10. Medium/Low: DoS bounds & upload size limits ---

    def test_stats_kinase_and_primitive_ttest_input_bounds(self):
        # StatsView clamps days to 1..365
        self.assertEqual(self.client.get(reverse('stats_summary', kwargs={'last_n_days': 0})).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get(reverse('stats_summary', kwargs={'last_n_days': 9999})).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get(reverse('stats_summary', kwargs={'last_n_days': 7})).status_code, status.HTTP_200_OK)

        # KinaseLibraryProxyView validates missing, non-alpha, and oversized sequences
        kinase_url = reverse('kinase_library_proxy')
        self.assertEqual(self.client.get(kinase_url).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get(kinase_url, {'sequence': 'A' * 201}).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.client.get(kinase_url, {'sequence': 'AAA123!'}).status_code, status.HTTP_400_BAD_REQUEST)

        # PrimitiveStatsTestView rejects malformed / oversized input cleanly
        ttest_url = reverse('primitive_stats_test')
        self.assertEqual(self.client.post(ttest_url, {}, format='json').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.client.post(ttest_url, {'type': 't-test', 'data': [[1, 2, 3], [4, 5, 6]]}, format='json').status_code,
            status.HTTP_200_OK,
        )

    @override_settings(CURTAIN_MAX_UPLOAD_BYTES=10)
    def test_curtain_direct_upload_enforces_max_size(self):
        self.client.force_authenticate(user=self.owner)
        res = self.client.post(
            reverse('curtain-list'),
            {'file': SimpleUploadedFile('big.json', b'{"data": "more than 10 bytes"}')},
            format='multipart',
        )
        self.assertEqual(res.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

    def test_unauthenticated_returns_401_and_jwt_ignores_admin_session_csrf(self):
        from rest_framework_simplejwt.tokens import AccessToken
        # Unauthenticated request to IsAuthenticated view returns 401 (not 403)
        res_unauth = self.client.post(reverse('user'))
        self.assertEqual(res_unauth.status_code, status.HTTP_401_UNAUTHORIZED)

        # Even when an admin session cookie is present in the browser, Bearer JWT works cross-origin without CSRF 403
        csrf_client = APIClient(enforce_csrf_checks=True)
        csrf_client.force_login(self.staff)
        jwt_token = str(AccessToken.for_user(self.owner))
        res_jwt = csrf_client.post(
            reverse('user'),
            HTTP_AUTHORIZATION=f'Bearer {jwt_token}',
            HTTP_ORIGIN='https://curtain.proteo.info',
        )
        self.assertEqual(res_jwt.status_code, status.HTTP_200_OK)
        self.assertEqual(res_jwt.data['username'], self.owner.username)
