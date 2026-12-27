// Tap-target classes: at least 44 px high on phones, compact again from `sm:` up.
export const TAP_LINK =
  'inline-flex items-center min-h-11 sm:min-h-0 text-primary underline underline-offset-2'
// Important: index.css's `label:has(> input)` rule (2.5rem) out-specifies a plain utility.
export const TAP_ROW = '!min-h-11 sm:!min-h-0'
// A checkbox is a 32 px box on phones (a thumb can hit it), the compact 20 px on desktop; its label row is the tap target.
export const TAP_CHECKBOX = 'size-8 sm:size-5 shrink-0'
