REGISTER_CPP_PLUGIN_TYPE_SOURCE_TEMPLATE = """

#include <{plugin_type_source_file}>
#include <rpp_plugin_types/{lib_name}/{class_name}_Adapter_Client.hpp>
#include <rpp_plugin_types/{lib_name}/{class_name}_Adapter_Server.hpp>
#include "rpp_cpp/plugin_def.hpp"

extern "C" std::uint32_t rpp_cpp_plugin_abi_version() {{
    return rpp::cpp_plugin_abi_version;
}}

extern "C" rpp::ServerAdapter* create_plugin_server(
        std::shared_ptr<rpp::RppLogger> logger) {{
        return static_cast<rpp::ServerAdapter*>(
            new {lib_name}::{class_name}::AdapterServer(std::move(logger)));
    }}

extern "C" void destroy_plugin_server(rpp::ServerAdapter* server) {{
        delete server;
    }}

extern "C" rpp::ClientAdapter* create_plugin_client(
        std::shared_ptr<rpp::RppLogger> logger) {{
        return static_cast<rpp::ClientAdapter*>(
            new {lib_name}::{class_name}::AdapterClient(std::move(logger)));
    }}

extern "C" void destroy_plugin_client(rpp::ClientAdapter* client) {{
        delete client;
    }}
"""
