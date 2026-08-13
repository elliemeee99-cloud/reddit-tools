import streamlit as st

st.set_page_config(page_title="Reddit Tools Dashboard")
st.title("🤖 Reddit 自动化工具看板")

st.write("欢迎来到我的数据看板！这是前端界面。")

if st.button("测试运行状态"):
    st.success("前端界面部署成功！")
