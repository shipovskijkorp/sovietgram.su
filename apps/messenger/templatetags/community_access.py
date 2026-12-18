from django import template
from django.urls import reverse

from ..chat_links import chat_url
from ..platform_community import community_url

register = template.Library()


@register.simple_tag
def community_link(view_name, arg, chat_id, message_id=None):
    url = reverse(view_name, args=[arg])
    if message_id:
        url += f"?message={int(message_id)}#message-{int(message_id)}"
    return community_url(url, chat_id)



@register.simple_tag(takes_context=True)
def chat_address(context, chat, message_id=None):
    request = context.get("request")
    url = getattr(chat, "url_ui", None) or chat_url(chat, request.user if request else None)
    if message_id:
        url += f"?message={int(message_id)}#message-{int(message_id)}"
    return community_url(url, chat.pk)
