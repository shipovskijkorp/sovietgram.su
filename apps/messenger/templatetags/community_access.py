from django import template
from django.urls import reverse

from ..platform_community import community_url

register = template.Library()


@register.simple_tag
def community_link(view_name, arg, chat_id, message_id=None):
    url = reverse(view_name, args=[arg])
    if message_id:
        url += f"?message={int(message_id)}#message-{int(message_id)}"
    return community_url(url, chat_id)
