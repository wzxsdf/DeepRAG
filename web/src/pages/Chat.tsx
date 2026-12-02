// 聊天页面 - ChatInterface(唯一实现); 历史会话列表已上移至全局侧栏(RootLayout > SidebarSessions)
// 旧版双实现(带useNewUI开关+死代码分支)已收敛删除, 历史版本见git

import ChatInterface from "@/components/ChatInterface"

export default function Chat() {
  return (
    <div className="flex h-full w-full">
      <ChatInterface />
    </div>
  )
}
