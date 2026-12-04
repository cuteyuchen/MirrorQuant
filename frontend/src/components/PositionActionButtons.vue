<script setup lang="ts">
import { useI18n } from "@/i18n";
import type { PositionAction } from "@/types/ui";

defineProps<{ disabled: boolean }>();
const emit = defineEmits<{ action: [kind: PositionAction] }>();
const { t } = useI18n();
</script>

<template>
  <div class="flex flex-wrap justify-end gap-1.5" @click.stop>
    <button type="button" class="button-secondary min-h-8 px-2 py-1 text-xs" :disabled="disabled" @click="emit('action', 'tp-sl')">{{ t("positionAction.tpSl") }}</button>
    <button type="button" class="button-danger min-h-8 px-2 py-1 text-xs" :disabled="disabled" @click="emit('action', 'close')">{{ t("positionAction.close") }}</button>
  </div>
</template>
