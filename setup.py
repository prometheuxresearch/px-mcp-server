import os
from setuptools import setup, find_packages

# Read version from version.txt
with open("version.txt", "r") as f:
    version = f.read().strip()
    
# Get the directory where setup.py is located
this_directory = os.path.abspath(os.path.dirname(__file__))

# Read the contents of README.md
with open(os.path.join(this_directory, 'README.md'), encoding='utf-8') as f:
    long_description = f.read()

setup(
    name="prometheux-mcp",
    version=version,
    packages=find_packages(where="src"),
    package_dir={"": "src"},
    install_requires=[
        # Capped below 2.0: the 2.x SDK removed the low-level `Server.list_tools`
        # and `Server.call_tool` decorators this server is built on, so an
        # uncapped install resolves to 2.x and fails on import. Lift the cap only
        # together with a port to the 2.x server API. 1.26 is the first release
        # whose resource reads carry ``_meta``, which the MCP Apps views need;
        # returning a CallToolResult (1.19) and elicitation (1.10) are older.
        "mcp>=1.26.0,<2.0.0",
        "httpx>=0.25.0",
        "pydantic>=2.0.0",
        "pydantic-settings>=2.0.0",
        "click>=8.0.0",
    ],
    entry_points={
        'console_scripts': [
            'prometheux-mcp=prometheux_mcp.__main__:main',
        ],
    },
    include_package_data=True,
    author='Prometheux Limited',
    author_email='davben@prometheux.co.uk, teodoro.baldazzi@prometheux.co.uk, support@prometheux.co.uk',
    description='Model Context Protocol (MCP) server for Prometheux - enabling AI agents to interact with projects and reasoning',
    long_description=long_description,
    long_description_content_type='text/markdown',
    url='https://github.com/prometheuxresearch/px-mcp-server',
    project_urls={
        'Documentation': 'https://docs.prometheux.ai/integrations/mcp/local',
        'Homepage': 'https://www.prometheux.ai',
    },
    classifiers=[
        'Development Status :: 4 - Beta',
        'Intended Audience :: Developers',
        'License :: OSI Approved :: BSD License',
        'Operating System :: OS Independent',
        'Programming Language :: Python :: 3',
        'Programming Language :: Python :: 3.10',
        'Programming Language :: Python :: 3.11',
        'Programming Language :: Python :: 3.12',
        'Programming Language :: Python :: 3.13',
        'Topic :: Scientific/Engineering :: Artificial Intelligence',
    ],
    python_requires='>=3.10',
    license='BSD-3-Clause',
)
