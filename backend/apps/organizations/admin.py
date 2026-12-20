from django.contrib import admin

from .models import Organization, OrganizationMember


class MemberInline(admin.TabularInline[OrganizationMember, Organization]):
    model = OrganizationMember
    extra = 0
    raw_id_fields = ("user",)


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin[Organization]):
    list_display = ("id", "name", "owner", "created_at")
    search_fields = ("name", "owner__email")
    raw_id_fields = ("owner",)
    inlines = (MemberInline,)
