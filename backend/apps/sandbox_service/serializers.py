from rest_framework import serializers

from .models import SandboxRun


class SandboxRunSerializer(serializers.ModelSerializer[SandboxRun]):
    class Meta:
        model = SandboxRun
        fields = (
            "id",
            "run_number",
            "attempt_number",
            "kind",
            "status",
            "check_command",
            "install_commands",
            "phase",
            "install_ok",
            "exit_code",
            "timed_out",
            "output_tail",
            "junit",
            "report_status",
            "test_results",
            "rerun_results",
            "error",
            "image",
            "duration_ms",
            "created_at",
            "started_at",
            "finished_at",
        )
        read_only_fields = fields
