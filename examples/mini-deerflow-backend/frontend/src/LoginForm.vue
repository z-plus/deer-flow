<script setup>
import { ref } from 'vue'
defineProps({ busy: Boolean, error: String, allowDefaultLogin: Boolean, allowRegistration: { type: Boolean, default: true } })
const emit = defineEmits(['authenticate'])
const email = ref(''), password = ref(''), form = ref(null)
function submit(action) {
  if (!form.value.reportValidity()) return
  emit('authenticate', { action, email: email.value, password: password.value })
  password.value = ''
}
</script>
<template>
  <main class="login-screen">
    <form ref="form" class="login-form" @submit.prevent="submit('login')">
      <span class="mark">◈</span><h1>Mini DeerFlow</h1><p>登录后访问你的对话与工作空间</p>
      <label>邮箱<input v-model="email" type="email" autocomplete="username" required maxlength="254" :disabled="busy"></label>
      <label>密码<input v-model="password" type="password" autocomplete="current-password" required minlength="6" maxlength="1024" :disabled="busy" placeholder="至少6个字符"></label>
      <p v-if="error" class="login-error" role="alert">{{ error }}</p>
      <button class="primary" :disabled="busy">{{ busy ? '正在验证…' : '登录' }}</button>
      <button v-if="allowRegistration" type="button" :disabled="busy" @click="submit('register')">注册普通账号</button>
      <!-- 默认入口不校验邮箱/密码表单，固定身份由服务端开关决定。 -->
      <button v-if="allowDefaultLogin" type="button" :disabled="busy" @click="emit('authenticate', { action: 'default-login' })">使用默认账号 local-user 登录</button>
      <small>登录凭据由安全 Cookie 管理。旧 local-user 对话不会自动转移到新账号。</small>
    </form>
  </main>
</template>
<style scoped>
.login-screen{display:grid;place-items:center;min-height:100vh;padding:24px;background:#f4f7f1}.login-form{width:min(100%,390px);padding:32px;background:#fff;border:1px solid #dce5d7;border-radius:18px;box-shadow:0 10px 40px #253a2810}.mark{color:#326b4b;font-size:30px}h1{font-size:24px;margin:8px 0}.login-form p,.login-form small{color:#788771;font-size:12px;line-height:1.8}.login-form label{display:block;font-size:12px;margin:18px 0}.login-form input{display:block;width:100%;box-sizing:border-box;padding:12px;margin-top:8px;border:1px solid #d4dfce;border-radius:8px;font:inherit}.login-form button{width:100%;margin:8px 0}.login-form small{display:block;margin-top:16px}.login-form .login-error{color:#a03d32}
</style>
