from django.urls import path

from apps.accounts import share_qr
from . import platform_community, community_directory, folder_sharing, gifs, sticker_discovery

from . import archive_controls, community_profiles, views, named_chats, scheduled, notifications, folders, stickers, shared_stickers, link_previews, moderation, discussions

app_name = "messenger"

urlpatterns = [
    path("", views.home, name="home"),
    path("contacts/", views.contacts, name="contacts"),
    path("search/", views.global_search, name="global_search"),
    path("communities/", community_directory.community_directory, name="community_directory"),
    path("sidebar/", views.sidebar_snapshot, name="sidebar_snapshot"),
    path("notifications/poll/", notifications.poll_sound_notifications, name="poll_sound_notifications"),
    path("chats/mark-all-read/", views.mark_all_chats_read, name="mark_all_chats_read"),
    path("chats/manage/", archive_controls.chat_list_action, name="chat_list_action"),
    path("chats/folders/", folders.chat_folders, name="chat_folders"),
    path("chats/folders/<int:folder_id>/share/", folder_sharing.manage_share, name="folder_share_manage"),
    path("chats/folders/<int:folder_id>/updates/", folder_sharing.folder_updates, name="folder_share_updates"),
    path("addfolder/<uuid:token>/", folder_sharing.shared_folder, name="shared_folder"),
    path("gifs/", gifs.gif_library, name="gif_library"),
    path("gifs/<int:gif_id>/image/", gifs.gif_image, name="gif_image"),
    path("gifs/<int:gif_id>/thumbnail/", gifs.gif_thumbnail, name="gif_thumbnail"),
    path("stickers/", stickers.sticker_packs, name="sticker_packs"),
    path("stickers/catalog/", sticker_discovery.sticker_catalog, name="sticker_catalog"),
    path("stickers/suggestions/", sticker_discovery.sticker_suggestions, name="sticker_suggestions"),
    path("stickers/<int:sticker_id>/image/", stickers.sticker_image, name="sticker_image"),
    path("addstickers/<uuid:token>/", shared_stickers.shared_sticker_pack, name="shared_sticker_pack"),
    path("addstickers/<uuid:token>/<int:sticker_id>/image/", shared_stickers.shared_sticker_image, name="shared_sticker_image"),
    path("chat/<int:chat_id>/link-preview/", link_previews.link_preview, name="link_preview"),
    path("create/", views.create_community, name="create_community"),
    path("join/<str:username>/", views.join_public_chat, name="join_public_chat"),
    path("communities/join/<str:username>/", views.join_public_chat, {"source": "directory"}, name="join_directory_chat"),
    path("invite/<str:token>/", community_profiles.join_invite, name="join_invite"),
    path("join-requests/", community_profiles.my_join_requests, name="my_join_requests"),
    path("contacts/<str:username>/add/", views.add_contact, name="add_contact"),
    path("contacts/<str:username>/remove/", views.remove_contact, name="remove_contact"),
    path("contacts/<str:username>/rename/", views.rename_contact, name="rename_contact"),
    path("saved/", views.saved_messages, name="saved_messages"),
    path("calls/", views.calls, name="calls"),
    path("chat/start/<str:username>/", views.start_chat, name="start_chat"),
    path("chat/<int:chat_id>/", views.chat_detail, name="chat"),
    path("chat/<str:address>", named_chats.direct_address, name="direct_address"),
    path("chat/<str:address>/", named_chats.direct_address),
    path("group/<str:address>", named_chats.community_address, {"chat_type": "group"}, name="group_address"),
    path("group/<str:address>/", named_chats.community_address, {"chat_type": "group"}),
    path("channel/<str:address>", named_chats.community_address, {"chat_type": "channel"}, name="channel_address"),
    path("channel/<str:address>/", named_chats.community_address, {"chat_type": "channel"}),
    path("chat/<int:chat_id>/platform-access/enter/", platform_community.enter, name="community_admin_enter"),
    path("chat/<int:chat_id>/platform-access/leave/", platform_community.leave, name="community_admin_leave"),
    path("chat/<int:chat_id>/export/", views.export_chat_history, name="export_chat_history"),
    path("chat/<int:chat_id>/profile/", community_profiles.community_profile, name="community_profile"),
    path("chat/<int:chat_id>/profile/settings/", community_profiles.community_settings, name="community_settings"),
    path("chat/<int:chat_id>/profile/statistics/", community_profiles.community_statistics, name="community_statistics"),
    path("chat/<int:chat_id>/profile/invites/", community_profiles.community_invite_action, name="community_invite_action"),
    path("chat/<int:chat_id>/profile/invites/<int:invite_id>/qr/", share_qr.invite_qr, name="invite_qr"),
    path("chat/<int:chat_id>/profile/join-requests/", community_profiles.community_join_request_action, name="community_join_request_action"),
    path("chat/<int:chat_id>/profile/moderation/", moderation.community_moderation, name="community_moderation"),
    path("chat/<int:chat_id>/profile/update/", community_profiles.community_profile_update, name="community_profile_update"),
    path("chat/<int:chat_id>/profile/members/", community_profiles.community_member_action, name="community_member_action"),
    path("chat/<int:chat_id>/profile/member-candidates/", community_profiles.community_member_candidates, name="community_member_candidates"),
    path("chat/<int:chat_id>/profile/action/", community_profiles.community_profile_action, name="community_profile_action"),
    path("chat/<int:chat_id>/send/", views.send_message, name="send_message"),
    path("chat/<int:chat_id>/scheduled/", scheduled.scheduled_messages, name="scheduled_messages"),
    path("chat/<int:chat_id>/scheduled/<int:scheduled_id>/", scheduled.scheduled_action, name="scheduled_action"),
    path("chat/<int:chat_id>/send-special/", views.send_special_message, name="send_special_message"),
    path("chat/<int:chat_id>/poll/", views.poll_messages, name="poll_messages"),
    path("chat/<int:chat_id>/views/", views.channel_post_views, name="channel_post_views"),
    path("chat/<int:chat_id>/history/", views.message_history, name="message_history"),
    path("chat/<int:chat_id>/history/target/", views.history_target, name="history_target"),
    path("chat/<int:chat_id>/gallery/", views.chat_gallery, name="chat_gallery"),
    path("chat/<int:chat_id>/read/", views.read_messages, name="read_messages"),
    path("chat/<int:chat_id>/search/", views.search_messages, name="search_messages"),
    path("chat/<int:chat_id>/mentions/", views.mention_candidates, name="mention_candidates"),
    path("chat/<int:chat_id>/markdown-preview/", views.markdown_preview, name="markdown_preview"),
    path("chat/<int:chat_id>/draft/", views.save_draft, name="save_draft"),
    path("chat/<int:chat_id>/typing/", views.typing, name="typing"),
    path("chat/<int:chat_id>/action/", views.chat_action, name="chat_action"),
    path("chat/<int:chat_id>/message/<int:message_id>/edit/", views.edit_message, name="edit_message"),
    path("chat/<int:chat_id>/message/<int:message_id>/reaction/", views.message_reaction, name="message_reaction"),
    path("chat/<int:chat_id>/message/<int:message_id>/reactors/", views.message_reactors, name="message_reactors"),
    path("chat/<int:chat_id>/message/<int:message_id>/discussion/", discussions.channel_discussion, name="channel_discussion"),
    path("chat/<int:chat_id>/message/<int:message_id>/discussion/action/", discussions.discussion_action, name="discussion_action"),
    path("chat/<int:chat_id>/message/<int:message_id>/discussion/media/<int:attachment_id>/", discussions.comment_media, name="comment_media"),
    path("chat/<int:chat_id>/message/<int:message_id>/delete/", views.delete_message, name="delete_message"),
    path("chat/<int:chat_id>/message/<int:message_id>/forward/", views.forward_message, name="forward_message"),
    path("chat/<int:chat_id>/message/<int:message_id>/pin/", views.pin_message, name="pin_message"),
    path("chat/<int:chat_id>/message/<int:message_id>/readers/", views.message_readers, name="message_readers"),
    path("chat/<int:chat_id>/message/<int:message_id>/special/", views.special_message_action, name="special_message_action"),
    path("attachment/<int:attachment_id>/view/", views.view_attachment, name="view_attachment"),
    path("attachment/<int:attachment_id>/thumbnail/", views.thumbnail_attachment, name="thumbnail_attachment"),
    path("attachment/<int:attachment_id>/played/", views.mark_voice_played, name="mark_voice_played"),
    path("attachment/<int:attachment_id>/download/", views.download_attachment, name="download_attachment"),
]

# Wrap only the explicitly scoped endpoints. All other requests continue to
# use ordinary participation rules, including in an administrative login.
urlpatterns = [
    path(str(route.pattern), platform_community.scoped_view(route.callback, route.name),
         route.default_args, name=route.name)
    if str(route.pattern).startswith(("chat/<int:chat_id>/", "attachment/<int:attachment_id>/"))
    and route.name not in {"community_admin_enter", "community_admin_leave"}
    else route
    for route in urlpatterns
]
