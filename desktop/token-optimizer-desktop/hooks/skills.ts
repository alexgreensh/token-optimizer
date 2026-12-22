// Everything about skills, registered in one place: register.tsx is over its size limit and may only shrink.
import type { On } from 'claude-code'
import { registerSkillBodies } from './skill-bodies.ts'
import { registerSkillHold } from './skill-hold.ts'

export function registerSkills(on: On): void {
  registerSkillHold(on)
  registerSkillBodies(on)
}
