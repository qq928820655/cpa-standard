import { ElMessageBox } from 'element-plus'
import { adminApi } from './api'

let unlockPromise = null

const getErrorDetail = (error) => String(error?.response?.data?.detail || error?.message || '')

export const isPassphraseRequiredError = (error) => getErrorDetail(error).includes('passphrase_required')

const promptUnlock = async () => {
  if (unlockPromise) return unlockPromise
  unlockPromise = (async () => {
    const result = await ElMessageBox.prompt('请输入 Key 密码加密口令（仅内存缓存 10 分钟，不会保存）', '解锁 Key 密码', {
      confirmButtonText: '解锁',
      cancelButtonText: '取消',
      inputType: 'password',
      inputPlaceholder: '输入加密口令',
    })
    await adminApi.unlockPasswordEncryption(result.value)
  })()
  try {
    await unlockPromise
  } finally {
    unlockPromise = null
  }
}

export const ensurePasswordEncryptionUnlocked = async () => {
  const status = await adminApi.getPasswordEncryptionStatus()
  if (!status?.enabled || status?.unlocked) return
  await promptUnlock()
}

// 余额查询等接口遇到 passphrase_required 时自动提示一次口令并重试
export const withPasswordDecryption = async (fn) => {
  try {
    return await fn()
  } catch (error) {
    if (!isPassphraseRequiredError(error)) throw error
    await promptUnlock()
    return await fn()
  }
}
