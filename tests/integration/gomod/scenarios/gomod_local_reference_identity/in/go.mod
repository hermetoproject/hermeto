// SPDX-License-Identifier: GPL-3.0-only
module example.com/app

go 1.21

require (
	example.com/local v0.0.0
	example.com/submodule v0.0.0
)

replace example.com/local => ./alias

replace example.com/submodule => ./submodule/component
