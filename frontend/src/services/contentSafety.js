import { API_BASE_URL } from '@/constants'
import { visitorHeaders } from '@/services/popularityService'

export const violationMessage = '所发布内容含违规信息'
const unavailable = '内容检查暂时不可用，请稍后重试'

function failure(detail) {
  const error = new Error(detail || unavailable)
  error.contentSafety = true
  return error
}

export async function checkImage(path) {
  try {
    let response, detail
    if (typeof document !== 'undefined') {
      const blob = await (await fetch(path)).blob()
      const form = new FormData()
      form.append('file', blob, 'content')
      response = await fetch(API_BASE_URL + '/content/image', {method:'POST', headers:visitorHeaders(), body:form})
      if (response.status === 204) return
      detail = (await response.json()).detail
    } else {
      response = await new Promise((resolve, reject) => uni.uploadFile({
        url:API_BASE_URL + '/content/image', name:'file', filePath:path,
        header:visitorHeaders(), timeout:120000, success:resolve, fail:reject,
      }))
      if (response.statusCode === 204) return
      detail = JSON.parse(response.data).detail
    }
    throw failure(typeof detail === 'string' ? detail : unavailable)
  } catch (error) {
    throw error.contentSafety ? error : failure(unavailable)
  }
}

export async function checkText(texts) {
  const values = texts.filter(value => typeof value === 'string' && value.trim())
  if (!values.length) return
  if (!uni.getStorageSync('gensticker.session.v1')?.access_token) throw failure('请先在「我的」中微信登录，再提交文字')
  let response
  try {
    response = await uni.request({url:API_BASE_URL + '/content/text', method:'POST', data:{texts:values}, header:visitorHeaders(), timeout:60000})
  } catch (_) {
    throw failure(unavailable)
  }
  if (response.statusCode !== 204) throw failure(response.data?.detail || unavailable)
}
