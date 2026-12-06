/*
Copyright 2024-2026 ChatterMate

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import AISetup from '@/components/ai/AISetup.vue'
import { aiService } from '@/services/ai'

vi.mock('@/composables/useEnterpriseFeatures', () => ({
  useEnterpriseFeatures: () => ({ hasEnterpriseModule: false }),
}))

vi.mock('@/composables/useUpgradePlan', () => ({
  useUpgradePlan: () => ({ upgradeText: '' }),
}))

vi.mock('@/utils/storage', () => ({
  useSubscriptionStorage: () => ({
    getCurrentSubscription: () => null,
    isSubscriptionActive: () => false,
    hasFeature: () => false,
  }),
}))

vi.mock('@/services/ai', () => ({
  aiService: { getProviders: vi.fn(), getOrganizationConfig: vi.fn(), updateAI: vi.fn() },
}))

const baseUrl = 'http://chattermate-plan:1455/v1'
const savedConfig = {
  id: 1,
  organization_id: 'test-org',
  model_type: 'OPENAI_COMPATIBLE',
  model_name: 'gpt-6-sol',
  is_active: true,
  settings: { base_url: baseUrl },
}

describe('AISetup saved API key', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(aiService.getOrganizationConfig).mockResolvedValue(savedConfig)
    vi.mocked(aiService.getProviders).mockResolvedValue([{
      value: 'OPENAI_COMPATIBLE',
      label: 'OpenAI-compatible',
      requires_api_key: true,
      custom_allowed: true,
      api_key_url: '',
      models: [],
      requires_base_url: true,
    }])
  })

  it('allows a model update with an empty API Key field for the same endpoint', async () => {
    const wrapper = mount(AISetup)
    await flushPromises()

    await wrapper.get('#customModel').setValue('gpt-6.2-sol')
    const apiKey = wrapper.get<HTMLInputElement>('#apiKey').element
    const form = wrapper.get<HTMLFormElement>('form')
    expect(apiKey.value).toBe('')
    expect(form.element.checkValidity()).toBe(true)
    expect(apiKey.placeholder).toBe('Saved API key')
    await form.trigger('submit')

    expect(aiService.updateAI).toHaveBeenCalledWith({
      model_type: 'OPENAI_COMPATIBLE',
      model_name: 'gpt-6.2-sol',
      base_url: baseUrl,
      reuse_saved_api_key: true,
    })
    wrapper.unmount()
  })

  it('requires a new key after changing the endpoint', async () => {
    const wrapper = mount(AISetup)
    await flushPromises()

    await wrapper.get('#baseUrl').setValue('https://new-provider.example/v1')
    const form = wrapper.get<HTMLFormElement>('form')
    expect(form.element.checkValidity()).toBe(false)
    await wrapper.get('#apiKey').setValue('new-test-key')
    expect(form.element.checkValidity()).toBe(true)
    await form.trigger('submit')

    expect(aiService.updateAI).toHaveBeenCalledWith({
      model_type: 'OPENAI_COMPATIBLE',
      model_name: 'gpt-6-sol',
      base_url: 'https://new-provider.example/v1',
      api_key: 'new-test-key',
    })
    wrapper.unmount()
  })
})
